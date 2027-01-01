"""Storage of development run details (one row per `development` run)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from ..domain.states import ACTIVE_STATES
from ..schemas.development import DevelopmentRecord
from .database import Database
from .models import DevelopmentRunRow, ProjectRow, RunRow


def _record(row: DevelopmentRunRow) -> DevelopmentRecord:
    return DevelopmentRecord.model_validate({column.name: getattr(row, column.name)
                                             for column in DevelopmentRunRow.__table__.columns})


def _dump(value: Any) -> Any:
    if isinstance(value, list):
        return [item.model_dump(mode="json") if hasattr(item, "model_dump") else item for item in value]
    return value


class SqlDevelopmentStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    def create(self, run_id: int, *, proposal_id: str, approval_hash: str, approval_comment_url: str | None,
               base_branch: str, run_dir: str, requested_model: str | None, **extra: Any) -> DevelopmentRecord:
        """`extra` sets more columns at creation, for example the parent run, feedback and workspace of a
        feedback round."""
        with self._db.session() as session:
            row = DevelopmentRunRow(run_id=run_id, proposal_id=proposal_id, approval_hash=approval_hash,
                                    approval_comment_url=approval_comment_url, base_branch=base_branch,
                                    run_dir=run_dir, requested_model=requested_model, workspace_state="none",
                                    models_used=[], attempts=[], checks=[], warnings=[], guard_failures=[],
                                    changed_files=[], feedback_round=0)
            for name, value in extra.items():
                setattr(row, name, value)
            session.add(row)
            session.flush()
            return _record(row)

    def update(self, run_id: int, **values: Any) -> DevelopmentRecord:
        with self._db.session() as session:
            row = session.get(DevelopmentRunRow, run_id)
            if row is None:
                raise KeyError(f"Development run {run_id} does not exist.")
            for name, value in values.items():
                setattr(row, name, _dump(value))
            session.flush()
            return _record(row)

    def add_warning(self, run_id: int, message: str) -> DevelopmentRecord:
        current = self.get(run_id)
        if current is None:
            raise KeyError(f"Development run {run_id} does not exist.")
        return self.update(run_id, warnings=[*current.warnings, message])

    def get(self, run_id: int) -> DevelopmentRecord | None:
        with self._db.session() as session:
            row = session.get(DevelopmentRunRow, run_id)
            return _record(row) if row else None

    def with_workspace(self, project_slug: str, issue_number: int | None = None) -> list[DevelopmentRecord]:
        """Development runs whose worktree still exists (not discarded), newest first."""
        query = (select(DevelopmentRunRow)
                 .join(RunRow, RunRow.id == DevelopmentRunRow.run_id)
                 .join(ProjectRow, ProjectRow.id == RunRow.project_id)
                 .where(ProjectRow.slug == project_slug, DevelopmentRunRow.workspace_state == "present"))
        if issue_number is not None:
            query = query.where(RunRow.issue_number == issue_number)
        with self._db.session() as session:
            return [_record(row) for row in session.scalars(query.order_by(DevelopmentRunRow.run_id.desc())).all()]

    def with_agent_pid(self) -> list[tuple[int, str, DevelopmentRecord]]:
        """(Issue number, provider, record) of runs that ended without recording that their agent ended, in any
        project, newest first."""
        query = (select(RunRow.issue_number, RunRow.provider, DevelopmentRunRow)
                 .join(RunRow, RunRow.id == DevelopmentRunRow.run_id)
                 .where(DevelopmentRunRow.agent_pid.is_not(None),
                        RunRow.state.not_in([state.value for state in ACTIVE_STATES]))
                 .order_by(DevelopmentRunRow.run_id.desc()))
        with self._db.session() as session:
            return [(issue, provider, _record(row)) for issue, provider, row in session.execute(query).all()]

    def for_runs(self, run_ids: list[int]) -> dict[int, DevelopmentRecord]:
        if not run_ids:
            return {}
        with self._db.session() as session:
            rows = session.scalars(select(DevelopmentRunRow).where(DevelopmentRunRow.run_id.in_(run_ids))).all()
            return {row.run_id: _record(row) for row in rows}
