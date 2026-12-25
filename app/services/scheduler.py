"""Requests analyses: validates limits, records queued runs and hands them to the background worker."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from ..db.runs import DuplicateRunError, RunRecord
from ..domain.errors import InputError
from ..domain.states import KIND_ANALYSIS, KIND_EVIDENCE
from ..logging_setup import get_logger
from ..schemas.issue import IssueSnapshot
from ..schemas.project import ProjectConfig
from .execution_service import ExecutionService
from .worker import AnalysisWorker, QueueFullError

log = get_logger("scheduler")


@dataclass
class BatchResult:
    batch_id: str
    queued: list[RunRecord] = field(default_factory=list)
    skipped: list[tuple[int, str]] = field(default_factory=list)


class AnalysisScheduler:
    def __init__(self, execution: ExecutionService, worker: AnalysisWorker) -> None:
        self._execution = execution
        self._worker = worker

    @property
    def worker(self) -> AnalysisWorker:
        return self._worker

    def request_analysis(self, project: ProjectConfig, number: int, *, issue_title: str | None = None) -> RunRecord:
        """Queue one analysis. Raises DuplicateRunError if the issue already has an active run."""
        self._ensure_capacity(1)
        run = self._execution.create_run(project, number, trigger="manual", issue_title=issue_title)
        self._submit(run, project)
        return run

    def request_evidence_check(self, project: ProjectConfig, number: int, *,
                               issue_title: str | None = None) -> RunRecord:
        """Queue an Evidence Check on its own (stages 2-5). Raises DuplicateRunError while one is active, and
        while a full analysis is active, because the analysis already includes an Evidence Check."""
        active = self._execution.active_run(project, number, kind=KIND_ANALYSIS)
        if active is not None:
            raise DuplicateRunError(
                f"Issue #{number} already has an analysis in progress (execution #{active.id}); it includes "
                "an Evidence Check.")
        self._ensure_capacity(1)
        run = self._execution.create_run(project, number, trigger="manual", issue_title=issue_title,
                                         kind=KIND_EVIDENCE)
        self._submit(run, project)
        return run

    def request_batch(self, project: ProjectConfig, numbers: list[int],
                      open_issues: dict[int, IssueSnapshot]) -> BatchResult:
        """Queue a bounded batch. Issues that are not open or already in progress are skipped, not failed."""
        numbers = list(dict.fromkeys(numbers))
        if not numbers:
            raise InputError("Select at least one issue to analyze.")
        limit = project.max_batch_size
        if len(numbers) > limit:
            raise InputError(
                f"You selected {len(numbers)} issues, but {project.name} allows at most {limit} per batch.",
                code="BATCH_LIMIT_EXCEEDED",
            )
        self._ensure_capacity(len(numbers))
        result = BatchResult(batch_id=uuid.uuid4().hex[:8])
        for number in numbers:
            issue = open_issues.get(number)
            if issue is None:
                result.skipped.append((number, "it is not an open issue in this repository"))
                continue
            try:
                run = self._execution.create_run(project, number, trigger="batch", batch_id=result.batch_id,
                                                 issue_title=issue.title)
            except DuplicateRunError:
                result.skipped.append((number, "an analysis is already queued or running"))
                continue
            try:
                self._submit(run, project)
            except QueueFullError:
                result.skipped.append((number, "the analysis queue is full"))
                continue
            result.queued.append(run)
        log.info("Batch %s: %d queued, %d skipped", result.batch_id, len(result.queued), len(result.skipped),
                 extra={"project": project.slug, "batch_id": result.batch_id})
        return result

    def _ensure_capacity(self, requested: int) -> None:
        free = self._worker.free_slots
        if free < requested:
            raise QueueFullError(
                f"The analysis queue has room for {free} more run{'s' if free != 1 else ''}, "
                f"but {requested} {'were' if requested != 1 else 'was'} requested."
            )

    def _submit(self, run: RunRecord, project: ProjectConfig) -> None:
        try:
            self._worker.submit(run.id, project)
        except QueueFullError as exc:
            self._execution.reject(run.id, exc)
            raise
