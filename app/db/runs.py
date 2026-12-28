"""Execution history (runs) stored in SQLite, with explicit state transitions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..domain.errors import ErrorInfo, FactoryError, error_info
from ..domain.states import (ACTIVE_STATES, IN_PROGRESS_STATES, KIND_ANALYSIS, KIND_DEVELOPMENT, KIND_EVIDENCE,
                             KIND_LABELS, KIND_PROMOTION, KIND_PULL_REQUEST, STATE_LABELS, RunState,
                             ensure_transition)
from ..logging_setup import get_logger
from .database import Database
from .models import ProjectRow, RunRow, utcnow
from .projects import project_id_for

log = get_logger("runs")

MAX_STORED_RAW_OUTPUT = 50_000
TRIGGER_LABELS = {"manual": "Manual", "batch": "Batch", "feedback": "Owner feedback"}


class DuplicateRunError(FactoryError):
    default_code = "DUPLICATE_RUN"


@dataclass(frozen=True)
class RunFailure:
    """A stored run error, shaped like FactoryError so templates can render it with error_panel."""

    code: str
    message: str
    detail: str | None
    info: ErrorInfo


@dataclass(frozen=True)
class RunRecord:
    id: int
    project_slug: str
    project_name: str
    repository: str
    issue_number: int
    issue_title: str | None
    kind: str
    trigger: str
    batch_id: str | None
    state: RunState
    provider: str
    model: str
    prompt_version: str
    queued_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    duration_ms: int | None
    attempts: int
    progress: str | None
    error_code: str | None
    error_message: str | None
    error_detail: str | None
    raw_output: str | None
    proposal_id: str | None
    warnings_count: int

    @property
    def state_label(self) -> str:
        return STATE_LABELS[self.state]

    @property
    def trigger_label(self) -> str:
        return TRIGGER_LABELS.get(self.trigger, self.trigger.capitalize())

    @property
    def kind_label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind.replace("_", " ").capitalize())

    @property
    def is_analysis(self) -> bool:
        return self.kind == KIND_ANALYSIS

    @property
    def is_development(self) -> bool:
        return self.kind == KIND_DEVELOPMENT

    @property
    def is_pull_request(self) -> bool:
        return self.kind == KIND_PULL_REQUEST

    @property
    def is_promotion(self) -> bool:
        return self.kind == KIND_PROMOTION

    @property
    def is_active(self) -> bool:
        return self.state in ACTIVE_STATES

    @property
    def issue_url(self) -> str:
        return f"https://github.com/{self.repository}/issues/{self.issue_number}"

    @property
    def failure(self) -> RunFailure | None:
        if not self.error_code:
            return None
        info = error_info(self.error_code)
        return RunFailure(self.error_code, self.error_message or info.title, self.error_detail, info)

    def status_text(self, queue_position: int | None = None) -> str:
        """One short English sentence describing where the run is, used by pages and the polling API."""
        if self.state == RunState.QUEUED:
            return f"Waiting in the queue (position {queue_position})" if queue_position else "Waiting in the queue"
        if self.state in IN_PROGRESS_STATES:
            step = (self.progress or "").strip()
            label = "Running" if self.state == RunState.RUNNING else STATE_LABELS[self.state]
            return f"{label}: {step[:1].lower()}{step[1:]}" if step else label
        if self.state == RunState.SUCCEEDED:
            return "Succeeded"
        if self.state == RunState.FAILED:
            return f"Failed ({self.error_code})" if self.error_code else "Failed"
        return "Interrupted"


def _record(row: RunRow, project: ProjectRow) -> RunRecord:
    return RunRecord(
        id=row.id,
        project_slug=project.slug,
        project_name=project.name,
        repository=project.repository,
        issue_number=row.issue_number,
        issue_title=row.issue_title,
        kind=row.kind,
        trigger=row.trigger,
        batch_id=row.batch_id,
        state=RunState(row.state),
        provider=row.provider,
        model=row.model,
        prompt_version=row.prompt_version,
        queued_at=row.queued_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
        duration_ms=row.duration_ms,
        attempts=row.attempts,
        progress=row.progress,
        error_code=row.error_code,
        error_message=row.error_message,
        error_detail=row.error_detail,
        raw_output=row.raw_output,
        proposal_id=row.proposal_id,
        warnings_count=row.warnings_count,
    )


def _elapsed_ms(start: datetime | None, end: datetime) -> int | None:
    return int((end - start).total_seconds() * 1000) if start else None


class RunRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def create(
        self,
        project_slug: str,
        issue_number: int,
        *,
        provider: str,
        model: str,
        prompt_version: str,
        trigger: str = "manual",
        batch_id: str | None = None,
        issue_title: str | None = None,
        kind: str = "issue_analysis",
    ) -> RunRecord:
        try:
            with self._db.session() as session:
                project_id = project_id_for(session, project_slug)
                row = RunRow(
                    project_id=project_id,
                    issue_number=issue_number,
                    issue_title=issue_title,
                    kind=kind,
                    trigger=trigger,
                    batch_id=batch_id,
                    state=RunState.QUEUED.value,
                    provider=provider,
                    model=model,
                    prompt_version=prompt_version,
                    queued_at=utcnow(),
                )
                session.add(row)
                session.flush()
                return _record(row, session.get(ProjectRow, project_id))
        except IntegrityError as exc:
            if kind == KIND_PROMOTION:
                raise DuplicateRunError("A promotion pull request is already being opened for this project.",
                                        detail="active run exists") from exc
            what = {KIND_ANALYSIS: "an analysis", KIND_EVIDENCE: "an Evidence Check",
                    KIND_PULL_REQUEST: "a pull request being opened"}.get(kind, "a development run")
            raise DuplicateRunError(
                f"Issue #{issue_number} already has {what} in progress.", detail="active run exists"
            ) from exc

    def start(self, run_id: int) -> RunRecord:
        now = utcnow()
        return self._transition(run_id, RunState.RUNNING, started_at=now, progress="Starting")

    def advance(self, run_id: int, state: RunState, progress: str | None = None) -> RunRecord:
        """Move a development run to its next in-progress state (the first move also sets the start time)."""
        with self._db.session() as session:
            row = self._load(session, run_id)
            ensure_transition(row.state, state)
            row.state = state.value
            if row.started_at is None:
                row.started_at = utcnow()
            row.progress = (progress or "")[:200] or None
            session.flush()
            return _record(row, session.get(ProjectRow, row.project_id))

    def set_progress(self, run_id: int, message: str) -> None:
        with self._db.session() as session:
            row = session.get(RunRow, run_id)
            if row is not None and row.state in {state.value for state in IN_PROGRESS_STATES}:
                row.progress = message[:200]

    def succeed(self, run_id: int, *, proposal_id: str | None, attempts: int, warnings_count: int,
                issue_title: str | None = None) -> RunRecord:
        values = {"proposal_id": proposal_id, "attempts": attempts, "warnings_count": warnings_count, "progress": None}
        if issue_title:
            values["issue_title"] = issue_title
        return self._finish(run_id, RunState.SUCCEEDED, **values)

    def fail(self, run_id: int, *, code: str, message: str, detail: str | None = None,
             raw_output: str | None = None, attempts: int = 0) -> RunRecord:
        return self._finish(
            run_id,
            RunState.FAILED,
            error_code=code,
            error_message=message,
            error_detail=detail,
            raw_output=(raw_output or "")[:MAX_STORED_RAW_OUTPUT] or None,
            attempts=attempts,
            progress=None,
        )

    def interrupt_active(self, *, code: str = "INTERRUPTED_BY_RESTART",
                         message: str = "The Factory stopped before this run finished.") -> int:
        now = utcnow()
        with self._db.session() as session:
            rows = session.scalars(select(RunRow).where(RunRow.state.in_([s.value for s in ACTIVE_STATES]))).all()
            for row in rows:
                ensure_transition(row.state, RunState.INTERRUPTED)
                row.state = RunState.INTERRUPTED.value
                row.finished_at = now
                row.duration_ms = _elapsed_ms(row.started_at, now)
                row.error_code = code
                row.error_message = message
                row.progress = None
            return len(rows)

    def get(self, run_id: int) -> RunRecord | None:
        with self._db.session() as session:
            result = session.execute(self._query().where(RunRow.id == run_id)).first()
            return _record(*result) if result else None

    def get_many(self, run_ids: list[int]) -> list[RunRecord]:
        if not run_ids:
            return []
        with self._db.session() as session:
            rows = session.execute(self._query().where(RunRow.id.in_(run_ids)).order_by(RunRow.id)).all()
            return [_record(run, project) for run, project in rows]

    def list(self, *, project_slug: str | None = None, states: set[RunState] | None = None,
             batch_id: str | None = None, kind: str | None = None, issue_number: int | None = None,
             limit: int = 50, offset: int = 0) -> list[RunRecord]:
        query = self._filtered(self._query(), project_slug, states, batch_id, kind)
        if issue_number is not None:
            query = query.where(RunRow.issue_number == issue_number)
        with self._db.session() as session:
            rows = session.execute(query.order_by(RunRow.id.desc()).limit(limit).offset(offset)).all()
            return [_record(run, project) for run, project in rows]

    def count(self, *, project_slug: str | None = None, states: set[RunState] | None = None,
              batch_id: str | None = None) -> int:
        query = self._filtered(
            select(func.count(RunRow.id)).join(ProjectRow, ProjectRow.id == RunRow.project_id),
            project_slug, states, batch_id,
        )
        with self._db.session() as session:
            return session.scalar(query) or 0

    def latest_for_issue(self, project_slug: str, issue_number: int, *, kind: str | None = None) -> RunRecord | None:
        query = self._filtered(self._query(), project_slug, None).where(RunRow.issue_number == issue_number)
        if kind is not None:
            query = query.where(RunRow.kind == kind)
        with self._db.session() as session:
            result = session.execute(query.order_by(RunRow.id.desc()).limit(1)).first()
            return _record(*result) if result else None

    def active_by_issue(self, project_slug: str, *, kind: str | None = None) -> dict[int, RunRecord]:
        """Queued or running runs of a project (optionally of one kind), keyed by issue number."""
        runs = self.list(project_slug=project_slug, states=set(ACTIVE_STATES), limit=500)
        return {run.issue_number: run for run in reversed(runs) if kind is None or run.kind == kind}

    def queue_positions(self) -> dict[int, int]:
        """Position (1 = next) of every queued analysis or Evidence Check. The analysis worker processes runs in id
        order; development runs have their own one-slot queue and no position."""
        with self._db.session() as session:
            ids = session.scalars(
                select(RunRow.id).where(RunRow.state == RunState.QUEUED.value,
                                        RunRow.kind.not_in([KIND_DEVELOPMENT, KIND_PULL_REQUEST, KIND_PROMOTION]))
                .order_by(RunRow.id)
            ).all()
        return {run_id: index for index, run_id in enumerate(ids, start=1)}

    def active_development(self) -> RunRecord | None:
        """The development run that is queued or in progress anywhere in the Factory, if any."""
        query = self._query().where(RunRow.kind == KIND_DEVELOPMENT,
                                    RunRow.state.in_([state.value for state in ACTIVE_STATES]))
        with self._db.session() as session:
            result = session.execute(query.order_by(RunRow.id.desc()).limit(1)).first()
            return _record(*result) if result else None

    # ------------------------------------------------------------------ internals

    @staticmethod
    def _query():
        return select(RunRow, ProjectRow).join(ProjectRow, ProjectRow.id == RunRow.project_id)

    @staticmethod
    def _filtered(query, project_slug: str | None, states: set[RunState] | None, batch_id: str | None = None,
                  kind: str | None = None):
        if project_slug:
            query = query.where(ProjectRow.slug == project_slug)
        if states:
            query = query.where(RunRow.state.in_([state.value for state in states]))
        if batch_id:
            query = query.where(RunRow.batch_id == batch_id)
        if kind:
            query = query.where(RunRow.kind == kind)
        return query

    def _transition(self, run_id: int, target: RunState, **values) -> RunRecord:
        with self._db.session() as session:
            row = self._load(session, run_id)
            ensure_transition(row.state, target)
            row.state = target.value
            for name, value in values.items():
                setattr(row, name, value)
            session.flush()
            return _record(row, session.get(ProjectRow, row.project_id))

    def _finish(self, run_id: int, target: RunState, **values) -> RunRecord:
        now = utcnow()
        with self._db.session() as session:
            row = self._load(session, run_id)
            ensure_transition(row.state, target)
            row.state = target.value
            row.finished_at = now
            row.duration_ms = _elapsed_ms(row.started_at or row.queued_at, now)
            for name, value in values.items():
                setattr(row, name, value)
            session.flush()
            record = _record(row, session.get(ProjectRow, row.project_id))
        log.info("Run %d %s", run_id, target.value,
                 extra={"run_id": run_id, "issue": record.issue_number, "project": record.project_slug,
                        "error_code": record.error_code, "duration_ms": record.duration_ms})
        return record

    @staticmethod
    def _load(session: Session, run_id: int) -> RunRow:
        row = session.get(RunRow, run_id)
        if row is None:
            raise FactoryError(f"Run {run_id} does not exist.", code="INVALID_INPUT")
        return row
