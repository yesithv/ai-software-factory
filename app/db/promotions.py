"""Storage of promotion runs (one row per `promotion` run, Slice 10)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from ..schemas.promotion import PromotionRecord
from .database import Database
from .models import ProjectRow, PromotionRow, RunRow


def _record(row: PromotionRow) -> PromotionRecord:
    return PromotionRecord.model_validate({column.name: getattr(row, column.name)
                                           for column in PromotionRow.__table__.columns})


def _dump(value: Any) -> Any:
    if isinstance(value, list):
        return [item.model_dump(mode="json") if hasattr(item, "model_dump") else item for item in value]
    if isinstance(value, dict):
        return {str(key): item for key, item in value.items()}
    return value


class SqlPromotionStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    def create(self, run_id: int, *, dev_branch: str, stable_branch: str, head_sha: str, title: str,
               **extra: Any) -> PromotionRecord:
        with self._db.session() as session:
            row = PromotionRow(run_id=run_id, dev_branch=dev_branch, stable_branch=stable_branch, head_sha=head_sha,
                               title=title, result="pending", ahead_by=0, behind_by=0, closing_issues=[],
                               keyword_issues=[], referenced_issues=[], issue_titles={}, issue_states={},
                               check_runs=[], warnings=[])
            for name, value in extra.items():
                setattr(row, name, _dump(value))
            session.add(row)
            session.flush()
            return _record(row)

    def update(self, run_id: int, **values: Any) -> PromotionRecord:
        with self._db.session() as session:
            row = session.get(PromotionRow, run_id)
            if row is None:
                raise KeyError(f"Promotion run {run_id} does not exist.")
            for name, value in values.items():
                setattr(row, name, _dump(value))
            session.flush()
            return _record(row)

    def get(self, run_id: int) -> PromotionRecord | None:
        with self._db.session() as session:
            row = session.get(PromotionRow, run_id)
            return _record(row) if row else None

    @staticmethod
    def _for_project(project_slug: str):
        return (select(PromotionRow)
                .join(RunRow, RunRow.id == PromotionRow.run_id)
                .join(ProjectRow, ProjectRow.id == RunRow.project_id)
                .where(ProjectRow.slug == project_slug))

    def latest(self, project_slug: str) -> PromotionRecord | None:
        """The newest promotion of a project that recorded a pull request."""
        query = (self._for_project(project_slug).where(PromotionRow.number.is_not(None))
                 .order_by(PromotionRow.run_id.desc()).limit(1))
        with self._db.session() as session:
            row = session.scalar(query)
            return _record(row) if row else None

    def open_for(self, project_slug: str) -> PromotionRecord | None:
        """The newest recorded promotion pull request whose last known state is open."""
        query = (self._for_project(project_slug)
                 .where(PromotionRow.number.is_not(None), PromotionRow.state == "open")
                 .order_by(PromotionRow.run_id.desc()).limit(1))
        with self._db.session() as session:
            row = session.scalar(query)
            return _record(row) if row else None

    def recorded_by_number(self, project_slug: str, number: int) -> PromotionRecord | None:
        query = (self._for_project(project_slug).where(PromotionRow.number == number)
                 .order_by(PromotionRow.run_id).limit(1))
        with self._db.session() as session:
            row = session.scalar(query)
            return _record(row) if row else None
