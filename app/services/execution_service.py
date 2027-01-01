"""Execution of analysis runs.

Each run is recorded as queued -> running -> succeeded / failed (or interrupted by a restart).

- An `issue_analysis` run: analysis (LLM) -> proposal saved -> Evidence Check (retrieval, assessment,
  validation) -> Evidence Check saved. The proposal is saved first, so a failing Evidence Check never loses it;
  the check is stored as partial or failed with its error instead, and the run still succeeds.
- An `evidence_check` run (the "Re-run evidence check" action) repeats only the Evidence Check.

Failures are stored with an error code, English guidance and, for invalid model output, the raw response
so a human can inspect it. Nothing is ever written to GitHub.
"""

from __future__ import annotations

from datetime import datetime, timezone

from ..db.evidence import SqlEvidenceStore
from ..db.proposals import SqlProposalStore
from ..db.runs import RunRecord, RunRepository
from ..domain.errors import FactoryError, InvalidModelOutput
from ..domain.states import KIND_ANALYSIS, KIND_EVIDENCE
from ..logging_setup import get_logger
from ..ports.github import GitHubReader
from ..prompts.evidence_assessment import PROMPT_VERSION as EVIDENCE_PROMPT_VERSION
from ..prompts.issue_analysis import PROMPT_VERSION
from ..schemas.evidence import EvidenceCheck
from ..schemas.issue import IssueSnapshot
from ..schemas.project import ProjectConfig
from .analysis_service import AnalysisService
from .evidence_check_service import EvidenceCheckService
from .stage_models import StageModels

log = get_logger("execution")


class ExecutionService:
    def __init__(self, analysis: AnalysisService, runs: RunRepository, proposals: SqlProposalStore, *,
                 evidence: EvidenceCheckService | None = None, evidence_store: SqlEvidenceStore | None = None,
                 github: GitHubReader | None = None, models: StageModels | None = None) -> None:
        """`models` gives the model of new runs and of each run; without it, `analysis` keeps its own."""
        self._analysis = analysis
        self._runs = runs
        self._proposals = proposals
        self._evidence = evidence
        self._evidence_store = evidence_store
        self._github = github
        self._models = models

    @property
    def evidence_enabled(self) -> bool:
        return self._evidence is not None and self._evidence_store is not None

    def create_run(self, project: ProjectConfig, number: int, *, trigger: str = "manual",
                   batch_id: str | None = None, issue_title: str | None = None,
                   kind: str = KIND_ANALYSIS) -> RunRecord:
        llm = self._models.llm() if self._models else None
        return self._runs.create(
            project.slug,
            number,
            provider=llm.provider_name if llm else self._analysis.provider_name,
            model=llm.model if llm else self._analysis.model,
            prompt_version=EVIDENCE_PROMPT_VERSION if kind == KIND_EVIDENCE else PROMPT_VERSION,
            trigger=trigger,
            batch_id=batch_id,
            issue_title=issue_title,
            kind=kind,
        )

    def analyze_now(self, project: ProjectConfig, number: int, *, trigger: str = "manual") -> RunRecord:
        """Record and execute an analysis in the calling thread."""
        run = self.create_run(project, number, trigger=trigger)
        return self.execute(run.id, project)

    def execute(self, run_id: int, project: ProjectConfig) -> RunRecord:
        run = self._runs.start(run_id)
        if run.kind == KIND_EVIDENCE:
            return self._execute_evidence(run, project)
        context = {"run_id": run_id, "project": project.slug, "issue": run.issue_number}
        try:
            analysis = self._analysis.using(self._models.llm_for_run(run)) if self._models else self._analysis
            outcome = analysis.analyze(
                project, run.issue_number, progress=lambda message: self._runs.set_progress(run_id, message)
            )
            proposal = self._proposals.save(
                project.slug, outcome.proposal, issue=outcome.issue, raw_output=outcome.raw_output, run_id=run_id
            )
        except InvalidModelOutput as exc:
            log.warning("Run %d: invalid model output", run_id, extra={**context, "error_code": exc.code})
            return self._runs.fail(run_id, code=exc.code, message=exc.message, detail=exc.detail,
                                   raw_output=exc.raw_output, attempts=exc.attempts)
        except FactoryError as exc:
            log.warning("Run %d failed: %s", run_id, exc.message, extra={**context, "error_code": exc.code})
            return self._runs.fail(run_id, code=exc.code, message=exc.message, detail=exc.detail)
        except Exception as exc:  # never leave a run stuck in "running"
            log.exception("Run %d crashed", run_id, extra={**context, "error_class": exc.__class__.__name__})
            return self._runs.fail(run_id, code="INTERNAL_ERROR",
                                   message=f"Unexpected error ({exc.__class__.__name__}) while analyzing the issue.")

        self.run_evidence_stage(project, outcome.issue, proposal_id=proposal.proposal_id, run_id=run_id)
        return self._runs.succeed(
            run_id,
            proposal_id=proposal.proposal_id,
            attempts=outcome.attempts,
            warnings_count=len(proposal.warnings),
            issue_title=outcome.issue.title,
        )

    def run_evidence_stage(self, project: ProjectConfig, issue: IssueSnapshot, *, proposal_id: str | None,
                           run_id: int | None) -> EvidenceCheck | None:
        """Stages 2-5 for an issue. Never raises: unexpected errors are stored as a failed Evidence Check."""
        if not self.evidence_enabled:
            return None
        context = {"run_id": run_id, "project": project.slug, "issue": issue.number, "stage": "evidence"}
        try:
            run = self._runs.get(run_id) if run_id else None
            evidence = self._evidence.using(self._models.llm_for_run(run)) if self._models and run else self._evidence
            check = evidence.run(
                project, issue, proposal_id=proposal_id, run_id=run_id,
                progress=(lambda message: self._runs.set_progress(run_id, message)) if run_id else None,
            )
        except Exception as exc:
            log.exception("Evidence Check crashed", extra={**context, "error_class": exc.__class__.__name__})
            now = datetime.now(timezone.utc)
            check = EvidenceCheck(
                project_slug=project.slug, repository=project.repository, issue_number=issue.number,
                proposal_id=proposal_id, run_id=run_id, status="failed", error_code="INTERNAL_ERROR",
                error_message=f"Unexpected error ({exc.__class__.__name__}) during the Evidence Check.",
                started_at=now, finished_at=now,
            )
        try:
            return self._evidence_store.save(project.slug, check, issue=issue)
        except Exception as exc:
            log.exception("Evidence Check could not be stored",
                          extra={**context, "error_class": exc.__class__.__name__})
            return None

    def _execute_evidence(self, run: RunRecord, project: ProjectConfig) -> RunRecord:
        context = {"run_id": run.id, "project": project.slug, "issue": run.issue_number}
        if not self.evidence_enabled or self._github is None:
            return self._runs.fail(run.id, code="INTERNAL_ERROR", message="The Evidence Check is not configured.")
        try:
            self._runs.set_progress(run.id, "Reading the issue from GitHub")
            issue = self._github.get_issue(project.repository, run.issue_number)
        except FactoryError as exc:
            log.warning("Run %d failed: %s", run.id, exc.message, extra={**context, "error_code": exc.code})
            return self._runs.fail(run.id, code=exc.code, message=exc.message, detail=exc.detail)
        current = self._proposals.latest(project.slug, run.issue_number)
        check = self.run_evidence_stage(project, issue, proposal_id=current.proposal_id if current else None,
                                        run_id=run.id)
        if check is None:
            return self._runs.fail(run.id, code="INTERNAL_ERROR", message="The Evidence Check could not be stored.")
        if check.status == "failed":
            return self._runs.fail(run.id, code=check.error_code or "INTERNAL_ERROR",
                                   message=check.error_message or "The Evidence Check failed.",
                                   raw_output=check.raw_model_output, attempts=check.attempts)
        return self._runs.succeed(run.id, proposal_id=None, attempts=check.attempts,
                                  warnings_count=len(check.messages), issue_title=issue.title)

    def reject(self, run_id: int, error: FactoryError) -> RunRecord:
        """Close a queued run that could not be handed to the worker."""
        return self._runs.fail(run_id, code=error.code, message=error.message, detail=error.detail)

    def active_run(self, project: ProjectConfig, number: int, *, kind: str | None = None) -> RunRecord | None:
        latest = self._runs.latest_for_issue(project.slug, number, kind=kind)
        return latest if latest is not None and latest.is_active else None

    def recover_interrupted(self) -> int:
        count = self._runs.interrupt_active()
        if count:
            log.warning("Marked %d unfinished run(s) as interrupted after a restart", count)
        return count
