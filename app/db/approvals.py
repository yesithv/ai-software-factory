"""Approval decision storage: an append-only log (SQLite triggers reject any UPDATE or DELETE).

A verification inserts a record only when a command is new or its outcome changed, so repeated checks do not grow
the log. The latest record of each comment is the one that counts.
"""

from __future__ import annotations

from sqlalchemy import func, select

from ..logging_setup import get_logger
from ..schemas.approval import ApprovalDecision
from .database import Database
from .models import ApprovalDecisionRow, ProjectRow
from .projects import project_id_for

log = get_logger("approval_store")

_FIELDS = ("issue_number", "proposal_id", "proposal_version", "approval_hash", "decision", "note", "actor_login",
           "actor_type", "comment_id", "comment_url", "comment_created_at", "verified_at", "result", "reason")


def _to_decision(row: ApprovalDecisionRow) -> ApprovalDecision:
    return ApprovalDecision(id=row.id, **{name: getattr(row, name) for name in _FIELDS})


class SqlApprovalStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    def add(self, project_slug: str, decisions: list[ApprovalDecision]) -> list[ApprovalDecision]:
        if not decisions:
            return []
        with self._db.session() as session:
            project_id = project_id_for(session, project_slug)
            rows = [ApprovalDecisionRow(project_id=project_id, **decision.model_dump(include=set(_FIELDS)))
                    for decision in decisions]
            session.add_all(rows)
            session.flush()
            for row in rows:
                log.info("Approval command recorded: %s %s (%s)", row.decision, row.result, row.reason or "valid",
                         extra={"project": project_slug, "issue": row.issue_number, "comment_id": row.comment_id})
            return [_to_decision(row) for row in rows]

    def latest_per_comment(self, project_slug: str, issue_number: int | None = None) -> list[ApprovalDecision]:
        """The latest record of each comment (oldest comment first)."""
        with self._db.session() as session:
            latest_ids = (
                select(func.max(ApprovalDecisionRow.id))
                .join(ProjectRow, ProjectRow.id == ApprovalDecisionRow.project_id)
                .where(ProjectRow.slug == project_slug)
                .group_by(ApprovalDecisionRow.issue_number, ApprovalDecisionRow.comment_id)
            )
            if issue_number is not None:
                latest_ids = latest_ids.where(ApprovalDecisionRow.issue_number == issue_number)
            rows = session.scalars(
                select(ApprovalDecisionRow).where(ApprovalDecisionRow.id.in_(latest_ids))
                .order_by(ApprovalDecisionRow.comment_created_at, ApprovalDecisionRow.comment_id)
            ).all()
            return [_to_decision(row) for row in rows]
