"""Proposal storage in SQLite.

Saving a proposal marks the previous current proposal of the same issue as superseded and stores the
exact issue snapshot the analysis was based on. The stored approval status is never changed here (always
pending); verified approval decisions live in the append-only `approval_decisions` log.
"""

from __future__ import annotations

from pydantic import ValidationError
from sqlalchemy import select, update

from ..logging_setup import get_logger
from ..schemas.analysis import AnalysisProposal
from ..schemas.approval import ProposalRef, compute_approval_hash
from ..schemas.issue import IssueSnapshot
from .database import Database
from .models import IssueSnapshotRow, ProjectRow, ProposalRow
from .projects import project_id_for

log = get_logger("proposals")

MAX_STORED_RAW_OUTPUT = 50_000


def _to_proposal(row: ProposalRow) -> AnalysisProposal | None:
    try:
        proposal = AnalysisProposal.model_validate_json(row.payload)
    except ValidationError:
        log.warning("Stored proposal %s could not be read and was skipped", row.id)
        return None
    return proposal.model_copy(update={"analysis_status": row.analysis_status, "run_id": row.run_id})


def snapshot_row(project_id: int, issue: IssueSnapshot) -> IssueSnapshotRow:
    """The exact issue text an analysis or Evidence Check was based on."""
    return IssueSnapshotRow(
        project_id=project_id,
        issue_number=issue.number,
        title=issue.title,
        body=issue.body,
        body_hash=issue.body_hash,
        state=issue.state,
        labels=list(issue.labels),
        author=issue.author,
        url=issue.url,
        source_id=issue.source_id,
        gh_created_at=issue.created_at,
        gh_updated_at=issue.updated_at,
        retrieved_at=issue.retrieved_at,
    )


class SqlProposalStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    def save(
        self,
        project_slug: str,
        proposal: AnalysisProposal,
        *,
        issue: IssueSnapshot | None = None,
        raw_output: str | None = None,
        run_id: int | None = None,
    ) -> AnalysisProposal:
        proposal = proposal.model_copy(update={"analysis_status": "current", "run_id": run_id})
        with self._db.session() as session:
            project_id = project_id_for(session, project_slug)
            snapshot_id = None
            if issue is not None:
                snapshot = snapshot_row(project_id, issue)
                session.add(snapshot)
                session.flush()
                snapshot_id = snapshot.id
            session.execute(
                update(ProposalRow)
                .where(ProposalRow.project_id == project_id, ProposalRow.issue_number == proposal.issue_number,
                       ProposalRow.analysis_status == "current")
                .values(analysis_status="superseded")
            )
            session.add(ProposalRow(
                id=proposal.proposal_id,
                project_id=project_id,
                issue_number=proposal.issue_number,
                snapshot_id=snapshot_id,
                run_id=run_id,
                analysis_status="current",
                approval_status=proposal.approval_status,
                content_hash=proposal.content_hash,
                issue_body_hash=proposal.issue_body_hash,
                provider=proposal.provider,
                model=proposal.model,
                prompt_version=proposal.prompt_version,
                classification=proposal.classification,
                recommendation=proposal.recommendation,
                confidence=proposal.confidence,
                created_at=proposal.created_at,
                payload=proposal.model_dump_json(),
                raw_output=(raw_output or "")[:MAX_STORED_RAW_OUTPUT] or None,
            ))
        return proposal

    def get(self, project_slug: str, proposal_id: str) -> AnalysisProposal | None:
        with self._db.session() as session:
            row = session.scalar(
                select(ProposalRow).join(ProjectRow, ProjectRow.id == ProposalRow.project_id)
                .where(ProjectRow.slug == project_slug, ProposalRow.id == proposal_id)
            )
            return _to_proposal(row) if row else None

    def latest(self, project_slug: str, issue_number: int) -> AnalysisProposal | None:
        with self._db.session() as session:
            row = session.scalar(
                self._for_project(project_slug)
                .where(ProposalRow.issue_number == issue_number, ProposalRow.analysis_status == "current")
            )
            return _to_proposal(row) if row else None

    def history(self, project_slug: str, issue_number: int) -> list[AnalysisProposal]:
        with self._db.session() as session:
            rows = session.scalars(
                self._for_project(project_slug)
                .where(ProposalRow.issue_number == issue_number)
                .order_by(ProposalRow.created_at.desc(), ProposalRow.analysis_status.asc())
            ).all()
            return [proposal for row in rows if (proposal := _to_proposal(row))]

    def latest_by_issue(self, project_slug: str) -> dict[int, AnalysisProposal]:
        with self._db.session() as session:
            rows = session.scalars(
                self._for_project(project_slug).where(ProposalRow.analysis_status == "current")
            ).all()
            return {proposal.issue_number: proposal for row in rows if (proposal := _to_proposal(row))}

    def raw_output(self, proposal_id: str) -> str | None:
        with self._db.session() as session:
            return session.scalar(select(ProposalRow.raw_output).where(ProposalRow.id == proposal_id))

    def approval_refs(self, project_slug: str, issue_number: int | None = None, *,
                      current_only: bool = False) -> list[ProposalRef]:
        """Each readable proposal with its approval hash, computed from stored data (payloads are not changed).
        Unreadable proposals are left out, so they can never be approved."""
        query = (
            select(ProposalRow, IssueSnapshotRow.title, IssueSnapshotRow.body)
            .join(ProjectRow, ProjectRow.id == ProposalRow.project_id)
            .outerjoin(IssueSnapshotRow, IssueSnapshotRow.id == ProposalRow.snapshot_id)
            .where(ProjectRow.slug == project_slug)
        )
        if issue_number is not None:
            query = query.where(ProposalRow.issue_number == issue_number)
        if current_only:
            query = query.where(ProposalRow.analysis_status == "current")
        refs = []
        with self._db.session() as session:
            for row, title, body in session.execute(query).all():
                proposal = _to_proposal(row)
                if proposal is None:
                    continue
                version = row.content_hash or proposal.compute_content_hash()
                approval_hash = compute_approval_hash(
                    repository=proposal.repository, issue_number=row.issue_number, proposal_id=row.id,
                    proposal_version=version, prompt_version=row.prompt_version,
                    issue_title=title if title is not None else proposal.issue_title, issue_body=body,
                )
                refs.append(ProposalRef(proposal_id=row.id, issue_number=row.issue_number, approval_hash=approval_hash,
                                        proposal_version=version, issue_body_hash=row.issue_body_hash,
                                        created_at=row.created_at, is_current=row.analysis_status == "current"))
        return refs

    @staticmethod
    def _for_project(project_slug: str):
        return (
            select(ProposalRow)
            .join(ProjectRow, ProjectRow.id == ProposalRow.project_id)
            .where(ProjectRow.slug == project_slug)
        )
