"""Storage of pull request runs (one row per `pull_request` run, Slice 9)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from ..schemas.pull_request import PullRequestRecord
from .database import Database
from .models import ProjectRow, PullRequestRow, RunRow


def _record(row: PullRequestRow) -> PullRequestRecord:
    return PullRequestRecord.model_validate({column.name: getattr(row, column.name)
                                             for column in PullRequestRow.__table__.columns})


def _dump(value: Any) -> Any:
    if isinstance(value, list):
        return [item.model_dump(mode="json") if hasattr(item, "model_dump") else item for item in value]
    return value


class SqlPullRequestStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    def create(self, run_id: int, *, development_run_id: int, approval_hash: str, branch: str, base_branch: str,
               base_sha: str, diff_sha256: str, title: str, **extra: Any) -> PullRequestRecord:
        with self._db.session() as session:
            row = PullRequestRow(run_id=run_id, development_run_id=development_run_id, approval_hash=approval_hash,
                                 branch=branch, base_branch=base_branch, base_sha=base_sha, diff_sha256=diff_sha256,
                                 title=title, result="pending", pushed=False, check_runs=[], warnings=[])
            for name, value in extra.items():
                setattr(row, name, _dump(value))
            session.add(row)
            session.flush()
            return _record(row)

    def update(self, run_id: int, **values: Any) -> PullRequestRecord:
        with self._db.session() as session:
            row = session.get(PullRequestRow, run_id)
            if row is None:
                raise KeyError(f"Pull request run {run_id} does not exist.")
            for name, value in values.items():
                setattr(row, name, _dump(value))
            session.flush()
            return _record(row)

    def get(self, run_id: int) -> PullRequestRecord | None:
        with self._db.session() as session:
            row = session.get(PullRequestRow, run_id)
            return _record(row) if row else None

    def recorded_for(self, development_run_id: int) -> PullRequestRecord | None:
        """The pull request recorded for a development run (opened by the Factory or found on GitHub), if any."""
        with self._db.session() as session:
            row = session.scalar(select(PullRequestRow).where(PullRequestRow.development_run_id == development_run_id,
                                                              PullRequestRow.number.is_not(None)))
            return _record(row) if row else None

    def recorded_by_number(self, project_slug: str, number: int) -> PullRequestRecord | None:
        """The pull request run of this project that recorded this pull request number, if any."""
        query = (select(PullRequestRow)
                 .join(RunRow, RunRow.id == PullRequestRow.run_id)
                 .join(ProjectRow, ProjectRow.id == RunRow.project_id)
                 .where(ProjectRow.slug == project_slug, PullRequestRow.number == number)
                 .order_by(PullRequestRow.run_id).limit(1))
        with self._db.session() as session:
            row = session.scalar(query)
            return _record(row) if row else None

    def latest_for(self, development_run_id: int) -> PullRequestRecord | None:
        """The newest pull request run of a development run, recorded or failed."""
        with self._db.session() as session:
            row = session.scalar(select(PullRequestRow).where(PullRequestRow.development_run_id == development_run_id)
                                 .order_by(PullRequestRow.run_id.desc()).limit(1))
            return _record(row) if row else None

    def commits_for(self, development_run_id: int) -> list[PullRequestRecord]:
        """Attempts of a development run that created a commit, newest first. `head_sha` is stored before the push,
        so it also covers an attempt that stopped before the push was recorded."""
        query = (select(PullRequestRow)
                 .where(PullRequestRow.development_run_id == development_run_id, PullRequestRow.head_sha.is_not(None))
                 .order_by(PullRequestRow.run_id.desc()))
        with self._db.session() as session:
            return [_record(row) for row in session.scalars(query).all()]

    def recorded_for_issue(self, project_slug: str, issue_number: int) -> list[PullRequestRecord]:
        """Recorded pull requests of an Issue, newest first."""
        query = (select(PullRequestRow)
                 .join(RunRow, RunRow.id == PullRequestRow.run_id)
                 .join(ProjectRow, ProjectRow.id == RunRow.project_id)
                 .where(ProjectRow.slug == project_slug, RunRow.issue_number == issue_number,
                        PullRequestRow.number.is_not(None))
                 .order_by(PullRequestRow.run_id.desc()))
        with self._db.session() as session:
            return [_record(row) for row in session.scalars(query).all()]

    def merged_into(self, project_slug: str, base_branch: str) -> list[tuple[int, PullRequestRecord]]:
        """(Issue number, record) of Factory pull requests last read as merged into `base_branch`, newest first
        (Slice 10)."""
        query = (select(RunRow.issue_number, PullRequestRow)
                 .join(PullRequestRow, PullRequestRow.run_id == RunRow.id)
                 .join(ProjectRow, ProjectRow.id == RunRow.project_id)
                 .where(ProjectRow.slug == project_slug, PullRequestRow.state == "merged",
                        PullRequestRow.base_branch == base_branch)
                 .order_by(PullRequestRow.run_id.desc()))
        with self._db.session() as session:
            return [(issue_number, _record(row)) for issue_number, row in session.execute(query).all()]
