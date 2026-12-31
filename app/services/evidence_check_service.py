"""Evidence Check: retrieval (deterministic) -> assessment (LLM) -> validation (deterministic).

The result is a set of candidates, never a confirmed duplicate or fix. If the model is unavailable or
returns invalid output, the check ends as `partial` with the retrieved candidates and a useful error;
the analysis proposal it belongs to is never affected. Nothing is written to GitHub.
"""

from __future__ import annotations

import copy
import re
import time
from datetime import datetime, timezone
from typing import Callable

from pydantic import ValidationError

from ..domain.errors import InvalidModelOutput, LLMError
from ..logging_setup import get_logger
from ..ports.llm import ChatMessage, LLMProvider
from ..prompts import evidence_assessment as prompt
from ..schemas.evidence import EvidenceCandidate, EvidenceCheck, ModelEvidenceAssessment, assessment_output_schema
from ..schemas.issue import IssueSnapshot
from ..schemas.project import ProjectConfig
from . import evidence as ev
from .evidence_retrieval import EvidenceRetriever

log = get_logger("evidence")

MAX_RAW_OUTPUT_CHARS = 20_000
NO_CANDIDATES_MESSAGE = "No candidates found."

ProgressCallback = Callable[[str], None]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


_LOCAL_ID = re.compile(r"\bC(\d{1,3})\b")


def _with_numbers(text: str, ids: dict[str, EvidenceCandidate]) -> str:
    """Replace the prompt's local IDs (C1, C2, ...) in AI text with the GitHub numbers they stand for."""
    def replace(match: re.Match) -> str:
        candidate = ids.get(f"C{match.group(1)}")
        return f"#{candidate.number}" if candidate is not None else match.group(0)
    return _LOCAL_ID.sub(replace, text or "")


def _with_numbers_in_reason(candidate: EvidenceCandidate, ids: dict[str, EvidenceCandidate]) -> EvidenceCandidate:
    return candidate.model_copy(update={"reason": _with_numbers(candidate.reason, ids)}) if candidate.reason else candidate


def _summarize(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors()[:5]:
        location = ".".join(str(item) for item in error.get("loc", ())) or "response"
        parts.append(f"{location}: {error.get('msg')}")
    return "; ".join(parts)


class EvidenceCheckService:
    def __init__(self, retriever: EvidenceRetriever, llm: LLMProvider, *, num_ctx: int = 8192,
                 max_attempts: int = 2, clock: Callable[[], float] = time.monotonic) -> None:
        self._retriever = retriever
        self._llm = llm
        self._num_ctx = num_ctx
        self._max_attempts = max(1, max_attempts)
        self._clock = clock

    def using(self, llm: LLMProvider) -> "EvidenceCheckService":
        """The same service with another model; models with a larger context window get all the candidates."""
        service = copy.copy(self)
        service._llm = llm
        service._num_ctx = getattr(llm, "context_tokens", self._num_ctx)
        return service

    @property
    def prompt_version(self) -> str:
        return prompt.PROMPT_VERSION

    @property
    def model(self) -> str:
        return self._llm.model

    def run(self, project: ProjectConfig, issue: IssueSnapshot, *, open_issues: list[IssueSnapshot] | None = None,
            proposal_id: str | None = None, run_id: int | None = None,
            progress: ProgressCallback | None = None) -> EvidenceCheck:
        notify = progress or (lambda message: None)
        started_at = _utcnow()
        context = {"run_id": run_id, "project": project.slug, "issue": issue.number}

        notify("Searching GitHub for related issues and pull requests")
        retrieval = self._retriever.retrieve(project, issue, open_issues=open_issues)
        base = dict(project_slug=project.slug, repository=project.repository, issue_number=issue.number,
                    proposal_id=proposal_id, run_id=run_id, terms=retrieval.terms, queries=retrieval.queries,
                    sources_searched=retrieval.sources_searched, started_at=started_at,
                    retrieval_ms=retrieval.duration_ms)
        messages = list(retrieval.messages)

        if retrieval.status == "failed":
            failures = [m for m in messages if " failed: " in m]
            return EvidenceCheck(**base, status="failed", candidates=retrieval.candidates, messages=messages,
                                 error_code=retrieval.error_code,
                                 error_message=failures[0] if failures else "GitHub could not be searched.",
                                 finished_at=_utcnow())

        to_assess = retrieval.for_model
        if not to_assess:
            if not retrieval.candidates:
                messages.append(NO_CANDIDATES_MESSAGE)
            return EvidenceCheck(**base, status=retrieval.status, candidates=retrieval.candidates,
                                 messages=messages, error_code=retrieval.error_code, finished_at=_utcnow())

        built = prompt.build_messages(issue, to_assess, num_ctx=self._num_ctx)
        dropped = {candidate.number for candidate in built.dropped}
        candidates = [c.model_copy(update={"sent_to_model": False,
                                           "validation_flags": [*c.validation_flags, ev.FLAG_DROPPED_FOR_CONTEXT]})
                      if c.number in dropped else c for c in retrieval.candidates]
        if dropped:
            messages.append(f"{len(dropped)} lower-ranked candidate{'s were' if len(dropped) != 1 else ' was'} not "
                            f"sent to the model to fit its context window (OLLAMA_NUM_CTX={self._num_ctx}).")
        llm_fields = dict(prompt_version=prompt.PROMPT_VERSION, model=self._llm.model,
                          dropped_for_context=len(dropped))

        notify(f"Waiting for {self._llm.model} to assess {len(built.ids)} candidate"
               f"{'s' if len(built.ids) != 1 else ''}")
        assessment_started = self._clock()
        try:
            output, raw_output, attempts = self._generate(built.messages, list(built.ids), context)
        except InvalidModelOutput as exc:
            return self._partial_after_llm_error(base, candidates, messages, llm_fields, exc, assessment_started,
                                                 raw_output=exc.raw_output, attempts=exc.attempts, context=context)
        except LLMError as exc:
            return self._partial_after_llm_error(base, candidates, messages, llm_fields, exc, assessment_started,
                                                 raw_output=None, attempts=0, context=context)
        assessment_ms = int((self._clock() - assessment_started) * 1000)

        texts = {cid: prompt.candidate_text(candidate) for cid, candidate in built.ids.items()}
        assessed, warnings = ev.validate_assessment(output, built.ids, built.target, texts)
        final = [_with_numbers_in_reason(assessed.get(candidate.number, candidate), built.ids)
                 for candidate in candidates]
        note = _with_numbers(output.note, built.ids)
        if note and ev.looks_spanish(note):
            warnings.append("The model's note is not written in English.")
        log.info("Evidence assessment for #%d finished", issue.number,
                 extra={**context, "stage": "assessment", "candidates": len(built.ids), "duration_ms": assessment_ms,
                        "model": self._llm.model})
        return EvidenceCheck(**base, **llm_fields, status=retrieval.status, candidates=final,
                             note=note, uncertainty=output.uncertainty, messages=[*messages, *warnings],
                             error_code=retrieval.error_code, raw_model_output=raw_output, attempts=attempts,
                             assessment_ms=assessment_ms, finished_at=_utcnow())

    # ------------------------------------------------------------------ internals

    def _partial_after_llm_error(self, base: dict, candidates: list[EvidenceCandidate], messages: list[str],
                                 llm_fields: dict, exc: LLMError, started: float, *, raw_output: str | None,
                                 attempts: int, context: dict) -> EvidenceCheck:
        log.warning("Evidence assessment failed: %s", exc.message,
                    extra={**context, "stage": "assessment", "error_code": exc.code})
        message = (f"The model could not assess the candidates: {exc.message} Links reported by GitHub are still "
                   "shown; the other candidates are listed without an assessment.")
        return EvidenceCheck(**base, **llm_fields, status="partial", candidates=candidates,
                             messages=[*messages, message], error_code=exc.code, error_message=message,
                             raw_model_output=(raw_output or "")[:MAX_RAW_OUTPUT_CHARS] or None, attempts=attempts,
                             assessment_ms=int((self._clock() - started) * 1000), finished_at=_utcnow())

    def _generate(self, messages: list[ChatMessage], ids: list[str],
                  context: dict) -> tuple[ModelEvidenceAssessment, str, int]:
        schema = assessment_output_schema(ids)
        conversation = list(messages)
        raw_output = ""
        last_error = ""
        for attempt in range(1, self._max_attempts + 1):
            response = self._llm.complete_json(conversation, schema)
            raw_output = response.content[:MAX_RAW_OUTPUT_CHARS]
            try:
                return ModelEvidenceAssessment.model_validate_json(response.content), raw_output, attempt
            except ValidationError as exc:
                last_error = _summarize(exc)
                if response.finish_reason == "length":
                    last_error = "the answer was cut off before it was complete; be more concise. " + last_error
                log.warning("Assessment attempt %d returned invalid output: %s", attempt, last_error,
                            extra={**context, "stage": "assessment", "error_code": "LLM_INVALID_OUTPUT"})
                conversation = [*messages, ChatMessage("assistant", response.content[:4000]),
                                prompt.correction_message(last_error)]
        raise InvalidModelOutput(
            f"The model did not return a valid assessment after {self._max_attempts} "
            f"attempt{'s' if self._max_attempts != 1 else ''}.",
            raw_output=raw_output, attempts=self._max_attempts, detail=last_error[:500],
        )
