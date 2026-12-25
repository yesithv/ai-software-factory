"""Evidence Check storage. Records are immutable: a re-run inserts a new record, and SQLite triggers reject
any UPDATE or DELETE of stored checks and candidates."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..logging_setup import get_logger
from ..schemas.evidence import EvidenceCandidate, EvidenceCheck, EvidenceQuery
from ..schemas.issue import IssueSnapshot
from .database import Database
from .models import EvidenceCandidateRow, EvidenceCheckRow, ProjectRow, ProposalRow, utcnow
from .projects import project_id_for
from .proposals import snapshot_row

log = get_logger("evidence_store")

MAX_STORED_RAW_OUTPUT = 50_000

_CANDIDATE_FIELDS = ("number", "kind", "title", "state", "state_reason", "merged_at", "closed_at", "url", "labels",
                     "excerpt", "sources", "score", "sent_to_model", "relation", "reason", "quote_from_target",
                     "quote_from_candidate", "validation_flags", "retrieved_at")


@dataclass(frozen=True)
class EvidenceCheckSummary:
    """A stored Evidence Check without its candidates (history lists and execution pages)."""

    id: int
    issue_number: int
    status: str
    created_at: datetime
    run_id: int | None
    proposal_id: str | None
    model: str | None
    prompt_version: str | None
    error_code: str | None

    @property
    def status_label(self) -> str:
        return self.status.capitalize()


def _summary(row: EvidenceCheckRow) -> EvidenceCheckSummary:
    return EvidenceCheckSummary(id=row.id, issue_number=row.issue_number, status=row.status, created_at=row.created_at,
                                run_id=row.run_id, proposal_id=row.proposal_id, model=row.model,
                                prompt_version=row.prompt_version, error_code=row.error_code)


def _to_check(row: EvidenceCheckRow, project: ProjectRow, candidates: list[EvidenceCandidateRow]) -> EvidenceCheck:
    return EvidenceCheck(
        id=row.id, project_slug=project.slug, repository=project.repository, issue_number=row.issue_number,
        proposal_id=row.proposal_id, run_id=row.run_id, status=row.status, prompt_version=row.prompt_version,
        model=row.model, terms=list(row.terms or []),
        queries=[EvidenceQuery.model_validate(query) for query in row.queries or []],
        sources_searched=list(row.sources_searched or []),
        candidates=[EvidenceCandidate.model_validate({name: getattr(c, name) for name in _CANDIDATE_FIELDS})
                    for c in sorted(candidates, key=lambda c: c.position)],
        note=row.note or "", uncertainty=row.uncertainty, messages=list(row.messages or []),
        error_code=row.error_code, error_message=row.error_message, raw_model_output=row.raw_model_output,
        started_at=row.started_at, finished_at=row.finished_at, retrieval_ms=row.retrieval_ms,
        assessment_ms=row.assessment_ms, attempts=row.attempts, dropped_for_context=row.dropped_for_context,
        created_at=row.created_at,
    )


class SqlEvidenceStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    def save(self, project_slug: str, check: EvidenceCheck, *, issue: IssueSnapshot | None = None) -> EvidenceCheck:
        """Insert a new, immutable Evidence Check (with the issue snapshot it was based on)."""
        with self._db.session() as session:
            project_id = project_id_for(session, project_slug)
            snapshot_id = None
            if check.proposal_id:
                snapshot_id = session.scalar(select(ProposalRow.snapshot_id).where(ProposalRow.id == check.proposal_id))
            if snapshot_id is None and issue is not None:
                snapshot = snapshot_row(project_id, issue)
                session.add(snapshot)
                session.flush()
                snapshot_id = snapshot.id
            row = EvidenceCheckRow(
                project_id=project_id, issue_number=check.issue_number, issue_snapshot_id=snapshot_id,
                proposal_id=check.proposal_id, run_id=check.run_id, prompt_version=check.prompt_version,
                model=check.model, status=check.status, terms=list(check.terms),
                queries=[query.model_dump(mode="json") for query in check.queries],
                sources_searched=list(check.sources_searched), messages=list(check.messages), note=check.note,
                uncertainty=check.uncertainty, started_at=check.started_at, finished_at=check.finished_at,
                retrieval_ms=check.retrieval_ms, assessment_ms=check.assessment_ms, attempts=check.attempts,
                dropped_for_context=check.dropped_for_context, error_code=check.error_code,
                error_message=check.error_message,
                raw_model_output=(check.raw_model_output or "")[:MAX_STORED_RAW_OUTPUT] or None,
                created_at=utcnow(),
            )
            session.add(row)
            session.flush()
            for position, candidate in enumerate(check.candidates):
                values = candidate.model_dump(include=set(_CANDIDATE_FIELDS))
                session.add(EvidenceCandidateRow(evidence_check_id=row.id, position=position, **values))
            session.flush()
            log.info("Evidence Check %d stored (%s)", row.id, check.status,
                     extra={"project": project_slug, "issue": check.issue_number, "run_id": check.run_id,
                            "stage": "persist", "candidates": len(check.candidates)})
            return check.model_copy(update={"id": row.id, "created_at": row.created_at})

    def get(self, project_slug: str, check_id: int) -> EvidenceCheck | None:
        with self._db.session() as session:
            found = session.execute(self._query(project_slug).where(EvidenceCheckRow.id == check_id)).first()
            return self._load(session, *found) if found else None

    def latest(self, project_slug: str, issue_number: int) -> EvidenceCheck | None:
        with self._db.session() as session:
            found = session.execute(
                self._query(project_slug).where(EvidenceCheckRow.issue_number == issue_number)
                .order_by(EvidenceCheckRow.id.desc()).limit(1)
            ).first()
            return self._load(session, *found) if found else None

    def history(self, project_slug: str, issue_number: int) -> list[EvidenceCheckSummary]:
        with self._db.session() as session:
            rows = session.execute(
                self._query(project_slug).where(EvidenceCheckRow.issue_number == issue_number)
                .order_by(EvidenceCheckRow.id.desc())
            ).all()
            return [_summary(row) for row, _ in rows]

    def latest_by_issue(self, project_slug: str) -> dict[int, EvidenceCheck]:
        with self._db.session() as session:
            latest_ids = (
                select(func.max(EvidenceCheckRow.id))
                .join(ProjectRow, ProjectRow.id == EvidenceCheckRow.project_id)
                .where(ProjectRow.slug == project_slug)
                .group_by(EvidenceCheckRow.issue_number)
            )
            rows = session.execute(self._query(project_slug).where(EvidenceCheckRow.id.in_(latest_ids))).all()
            return {row.issue_number: self._load(session, row, project) for row, project in rows}

    def by_runs(self, run_ids: list[int]) -> dict[int, EvidenceCheckSummary]:
        if not run_ids:
            return {}
        with self._db.session() as session:
            rows = session.scalars(select(EvidenceCheckRow).where(EvidenceCheckRow.run_id.in_(run_ids))
                                   .order_by(EvidenceCheckRow.id)).all()
            return {row.run_id: _summary(row) for row in rows}

    @staticmethod
    def _query(project_slug: str):
        return (select(EvidenceCheckRow, ProjectRow).join(ProjectRow, ProjectRow.id == EvidenceCheckRow.project_id)
                .where(ProjectRow.slug == project_slug))

    @staticmethod
    def _load(session: Session, row: EvidenceCheckRow, project: ProjectRow) -> EvidenceCheck:
        candidates = session.scalars(
            select(EvidenceCandidateRow).where(EvidenceCandidateRow.evidence_check_id == row.id)).all()
        return _to_check(row, project, list(candidates))
