"""Execution of analysis runs.

Each analysis is recorded as a run: queued -> running -> succeeded / failed (or interrupted by a
restart). Failures are stored with an error code, English guidance and, for invalid model output,
the raw response so a human can inspect it. Nothing is ever written to GitHub.
"""

from __future__ import annotations

from ..db.proposals import SqlProposalStore
from ..db.runs import RunRecord, RunRepository
from ..domain.errors import FactoryError, InvalidModelOutput
from ..logging_setup import get_logger
from ..prompts.issue_analysis import PROMPT_VERSION
from ..schemas.project import ProjectConfig
from .analysis_service import AnalysisService

log = get_logger("execution")


class ExecutionService:
    def __init__(self, analysis: AnalysisService, runs: RunRepository, proposals: SqlProposalStore) -> None:
        self._analysis = analysis
        self._runs = runs
        self._proposals = proposals

    def create_run(self, project: ProjectConfig, number: int, *, trigger: str = "manual",
                   batch_id: str | None = None, issue_title: str | None = None) -> RunRecord:
        return self._runs.create(
            project.slug,
            number,
            provider=self._analysis.provider_name,
            model=self._analysis.model,
            prompt_version=PROMPT_VERSION,
            trigger=trigger,
            batch_id=batch_id,
            issue_title=issue_title,
        )

    def analyze_now(self, project: ProjectConfig, number: int, *, trigger: str = "manual") -> RunRecord:
        """Record and execute an analysis in the calling thread."""
        run = self.create_run(project, number, trigger=trigger)
        return self.execute(run.id, project)

    def execute(self, run_id: int, project: ProjectConfig) -> RunRecord:
        run = self._runs.start(run_id)
        context = {"run_id": run_id, "project": project.slug, "issue": run.issue_number}
        try:
            outcome = self._analysis.analyze(
                project, run.issue_number, progress=lambda message: self._runs.set_progress(run_id, message)
            )
            proposal = self._proposals.save(
                project.slug, outcome.proposal, issue=outcome.issue, raw_output=outcome.raw_output, run_id=run_id
            )
            return self._runs.succeed(
                run_id,
                proposal_id=proposal.proposal_id,
                attempts=outcome.attempts,
                warnings_count=len(proposal.warnings),
                issue_title=outcome.issue.title,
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

    def reject(self, run_id: int, error: FactoryError) -> RunRecord:
        """Close a queued run that could not be handed to the worker."""
        return self._runs.fail(run_id, code=error.code, message=error.message, detail=error.detail)

    def recover_interrupted(self) -> int:
        count = self._runs.interrupt_active()
        if count:
            log.warning("Marked %d unfinished run(s) as interrupted after a restart", count)
        return count
