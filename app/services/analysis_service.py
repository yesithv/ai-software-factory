"""Issue Analysis: GitHub issue -> LLM -> validated, evidence-checked proposal.

The service never writes to GitHub. Its result is always a proposal pending human approval.
"""

from __future__ import annotations

import copy
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from pydantic import ValidationError

from ..domain.errors import InvalidModelOutput
from ..logging_setup import get_logger
from ..ports.github import GitHubReader
from ..ports.llm import ChatMessage, LLMProvider
from ..prompts import issue_analysis as prompt
from ..schemas.analysis import (
    AnalysisProposal,
    EvidenceSummary,
    ModelAnalysis,
    ProposalConstraint,
    ProposalFact,
    model_output_schema,
)
from ..schemas.issue import IssueSnapshot
from ..schemas.project import ProjectConfig
from . import evidence as ev

log = get_logger("analysis")

MAX_RAW_OUTPUT_CHARS = 20_000
# Recommendations that move an issue forward; prompt-injection text downgrades them to "needs clarification".
INJECTION_DOWNGRADED = frozenset({"ready_for_human_review", "possible_duplicate"})

ProgressCallback = Callable[[str], None]


@dataclass
class AnalysisOutcome:
    proposal: AnalysisProposal
    issue: IssueSnapshot
    raw_output: str
    attempts: int
    warnings: list[str] = field(default_factory=list)


def _summarize_validation_error(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors()[:5]:
        location = ".".join(str(item) for item in error.get("loc", ())) or "response"
        parts.append(f"{location}: {error.get('msg')}")
    return "; ".join(parts)


class AnalysisService:
    def __init__(self, github: GitHubReader, llm: LLMProvider, *, max_attempts: int = 2) -> None:
        self._github = github
        self._llm = llm
        self._max_attempts = max(1, max_attempts)
        self._schema = model_output_schema()

    def using(self, llm: LLMProvider) -> "AnalysisService":
        """The same service with another model."""
        service = copy.copy(self)
        service._llm = llm
        return service

    @property
    def provider_name(self) -> str:
        return self._llm.provider_name

    @property
    def model(self) -> str:
        return self._llm.model

    def analyze(self, project: ProjectConfig, number: int, *, progress: ProgressCallback | None = None) -> AnalysisOutcome:
        notify = progress or (lambda message: None)
        started = time.monotonic()
        context = {"project": project.slug, "issue": number, "provider": self._llm.provider_name, "model": self._llm.model}

        notify("Reading the issue from GitHub")
        issue = self._github.get_issue(project.repository, number)

        messages, truncated = prompt.build_messages(project, issue)
        notify(f"Waiting for {self._llm.model}")
        analysis, raw_output, attempts = self._generate(messages, context, notify)

        notify("Checking the analysis against the issue")
        proposal = self._build_proposal(project, issue, analysis, [], truncated, attempts, started)
        log.info("Analysis proposal %s created", proposal.proposal_id,
                 extra={**context, "duration_ms": proposal.duration_ms})
        return AnalysisOutcome(proposal=proposal, issue=issue, raw_output=raw_output, attempts=attempts,
                               warnings=proposal.warnings)

    # ------------------------------------------------------------------ steps

    def _generate(self, messages: list[ChatMessage], context: dict,
                  notify: ProgressCallback) -> tuple[ModelAnalysis, str, int]:
        conversation = list(messages)
        last_error = ""
        raw_output = ""
        for attempt in range(1, self._max_attempts + 1):
            if attempt > 1:
                notify(f"Asking {self._llm.model} to correct an invalid answer "
                       f"(attempt {attempt} of {self._max_attempts})")
            response = self._llm.complete_json(conversation, self._schema)
            raw_output = response.content[:MAX_RAW_OUTPUT_CHARS]
            try:
                return ModelAnalysis.model_validate_json(response.content), raw_output, attempt
            except ValidationError as exc:
                last_error = _summarize_validation_error(exc)
                if response.finish_reason == "length":
                    last_error = "the answer was cut off before it was complete; be more concise. " + last_error
                log.warning("Attempt %d returned invalid output: %s", attempt, last_error,
                            extra={**context, "error_code": "LLM_INVALID_OUTPUT"})
                conversation = [*messages, ChatMessage("assistant", response.content[:4000]),
                                prompt.correction_message(last_error)]
        raise InvalidModelOutput(
            f"The model did not return a valid analysis after {self._max_attempts} "
            f"attempt{'s' if self._max_attempts != 1 else ''}.",
            raw_output=raw_output,
            attempts=self._max_attempts,
            detail=last_error[:500],
        )

    def _build_proposal(
        self,
        project: ProjectConfig,
        issue: IssueSnapshot,
        analysis: ModelAnalysis,
        evidence_issues: list[IssueSnapshot],
        truncated: bool,
        attempts: int,
        started: float,
    ) -> AnalysisProposal:
        source = ev.issue_source_text(issue)
        facts = [ProposalFact(statement=f.statement, quote=ev.verify_quote(f.source_quote, source))
                 for f in analysis.observed_facts]
        constraints = [ProposalConstraint(meaning=c.meaning, quote=ev.verify_quote(c.quote, source))
                       for c in analysis.constraints]
        references = ev.filter_references(analysis, issue, evidence_issues)

        warnings: list[str] = []
        untraced = sum(1 for fact in facts if fact.quote.status == "not_found")
        if untraced:
            warnings.append(f"{untraced} observed fact{'s' if untraced != 1 else ''} could not be traced to the "
                            "issue text. Treat them as unverified AI statements.")
        untraced_constraints = sum(1 for c in constraints if c.quote.status == "not_found")
        if untraced_constraints:
            warnings.append(f"{untraced_constraints} constraint{'s' if untraced_constraints != 1 else ''} could not "
                            "be found in the issue text. Check the original issue before relying on them.")
        if not constraints:
            warnings.append("The model reported no explicit constraints. Read the original issue for limitations.")
        copied = sum(1 for fact in analysis.observed_facts if ev.untranslated_copy(fact.statement, issue))
        if copied:
            warnings.append(f"{copied} observed fact{' repeats' if copied == 1 else 's repeat'} the issue text word "
                            "for word instead of restating it in English. Rely on the quoted original text.")
        numbers = ev.unsupported_numbers(
            [analysis.summary, *(fact.statement for fact in analysis.observed_facts),
             *(constraint.meaning for constraint in analysis.constraints), *analysis.suggested_acceptance_criteria],
            issue,
        )
        if numbers:
            warnings.append(f"The analysis uses numbers that do not appear in the issue ({', '.join(numbers[:5])}). "
                            "Treat them as AI assumptions and confirm them with the issue author.")
        mentions = ev.unverified_mentions(analysis, issue, [other.number for other in evidence_issues])
        if mentions:
            listed = ", ".join(f"#{n}" for n in mentions)
            warnings.append(f"The analysis mentions {listed}, which is not in the issue text or the retrieved "
                            "evidence. Treat it as unverified.")
        markers = ev.injection_markers(issue)
        if markers:
            warnings.append("The issue contains text that looks like instructions to an AI system "
                            f"(\u201c{markers[0][:80]}\u201d). It was treated as untrusted data and not followed.")
        if truncated:
            warnings.append(f"The issue text is longer than {prompt.MAX_BODY_CHARS:,} characters; "
                            "only the beginning was analyzed.")

        kept, conflicts = ev.constraint_conflicts(constraints, {
            "assumptions": analysis.assumptions,
            "suggested_acceptance_criteria": analysis.suggested_acceptance_criteria,
        })
        if conflicts:
            count = len(conflicts)
            warnings.append(f"{count} AI statement{'s' if count != 1 else ''} contradict{'s' if count == 1 else ''} "
                            f"the issue constraint \u201c{conflicts[0].constraint_quote}\u201d and "
                            f"{'was' if count == 1 else 'were'} moved to \u201cConflicts with issue constraints\u201d. "
                            "Do not rely on them.")
        no_increase = ev.no_increase_constraints(constraints)
        if no_increase and ev.contradicts_no_increase(analysis.summary):
            warnings.append(f"The AI summary appears to contradict the issue constraint \u201c{no_increase[0]}\u201d. "
                            "Rely on the original issue text.")

        recommendation = analysis.recommendation
        rationale = analysis.recommendation_rationale
        confidence = analysis.confidence
        if recommendation == "possible_duplicate" and not references.duplicates:
            recommendation = "needs_clarification"
            rationale = ("Changed by the Factory: duplicates are checked by the Evidence Check, not by the analysis. "
                         f"Model rationale: {analysis.recommendation_rationale}").strip()
            warnings.append("The model recommended \u201cPossible duplicate\u201d without an evidence-backed duplicate, "
                            "so the Factory changed the recommendation to \u201cNeeds clarification\u201d.")
        if markers and (recommendation in INJECTION_DOWNGRADED or confidence != "low"):
            # Text aimed at an AI system may have steered the model: only downgrade, never upgrade.
            if recommendation in INJECTION_DOWNGRADED:
                recommendation = "needs_clarification"
                rationale = ("Changed by the Factory: the issue contains instructions aimed at an AI system. "
                             f"Model rationale: {analysis.recommendation_rationale}").strip()
            confidence = "low"
            warnings.append("Because the issue contains instructions aimed at an AI system, the Factory set the "
                            "recommendation to \u201cNeeds clarification\u201d and the confidence to low.")

        proposal = AnalysisProposal(
            proposal_id=uuid.uuid4().hex,
            repository=issue.repository,
            issue_number=issue.number,
            issue_title=issue.title,
            issue_url=issue.url,
            issue_body_hash=issue.body_hash,
            issue_updated_at=issue.updated_at,
            provider=self._llm.provider_name,
            model=self._llm.model,
            prompt_version=prompt.PROMPT_VERSION,
            created_at=datetime.now(timezone.utc),
            duration_ms=int((time.monotonic() - started) * 1000),
            attempts=attempts,
            classification=analysis.classification,
            summary=analysis.summary,
            observed_facts=facts,
            constraints=constraints,
            missing_information=analysis.missing_information,
            suggested_acceptance_criteria=kept["suggested_acceptance_criteria"],
            questions=analysis.questions,
            assumptions=kept["assumptions"],
            duplicate_candidates=references.duplicates,
            resolved_candidates=references.resolved,
            discarded_references=references.discarded,
            constraint_conflicts=conflicts,
            confidence=confidence,
            confidence_note=analysis.confidence_note,
            recommendation=recommendation,
            recommendation_rationale=rationale,
            warnings=warnings,
            evidence=EvidenceSummary(
                other_open_issues=[other.number for other in evidence_issues],
                issue_truncated=truncated,
            ),
        )
        return proposal.with_content_hash()
