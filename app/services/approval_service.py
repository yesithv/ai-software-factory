"""Approval Gate: verifies the owner's decisions from Issue comments on GitHub (read-only).

A check reads the Issue and all its comments with GET requests, verifies every command and appends what changed to
the decision log. The state shown for a proposal is always derived from that log and the Issue as it is now, so
it fails closed: a re-analysis supersedes an approval, and an edited or closed Issue makes it stale.
"""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from ..db.approvals import SqlApprovalStore
from ..db.proposals import SqlProposalStore
from ..domain.errors import FactoryError, InputError
from ..logging_setup import get_logger
from ..ports.github import ApprovalReader
from ..schemas.analysis import AnalysisProposal
from ..schemas.approval import ApprovalDecision, ProposalRef
from ..schemas.issue import IssueSnapshot
from ..schemas.project import ProjectConfig
from .approval import ApprovalView, changed_records, resolve, verify_comments

log = get_logger("approvals")

# A batch check stops starting new Issues after this many seconds, and checks at most this many Issues.
BATCH_BUDGET_S = 60.0
BATCH_MAX_ISSUES = 20


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class ApprovalCheckResult:
    issue_number: int
    view: ApprovalView
    commands_found: int
    recorded: int

    @property
    def summary(self) -> str:
        view = self.view
        prefix = f"Approval check of issue #{self.issue_number}:"
        if view.decision is not None:
            text = (f"{prefix} {view.decision.decision_label} by @{view.decision.actor_login} "
                    f"(comment of {view.decision.comment_created_at.strftime('%Y-%m-%d %H:%M UTC')}).")
        elif view.state == "stale":
            text = (f"{prefix} the proposal is Stale because the Issue was edited or closed after the analysis. "
                    "Analyze the Issue again to get a new hash.")
        elif self.commands_found:
            text = f"{prefix} no valid decision found; the proposal stays Pending approval."
        else:
            text = f"{prefix} no approval command found in the Issue comments; the proposal stays Pending approval."
        ignored = len(view.ignored)
        if ignored:
            text += f" {ignored} command{'' if ignored == 1 else 's'} ignored (reasons are listed under Approval)."
        return text


@dataclass
class BatchApprovalResult:
    checked: list[ApprovalCheckResult] = field(default_factory=list)
    failed: list[tuple[int, FactoryError]] = field(default_factory=list)
    skipped: list[int] = field(default_factory=list)

    def count(self, state: str) -> int:
        return sum(1 for result in self.checked if result.view.state == state)


class ApprovalService:
    def __init__(self, github: ApprovalReader, proposals: SqlProposalStore, store: SqlApprovalStore, *, approver: str,
                 clock: Callable[[], datetime] = _utcnow, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._github = github
        self._proposals = proposals
        self._store = store
        self._approver = approver
        self._clock = clock
        self._monotonic = monotonic

    @property
    def approver(self) -> str:
        return self._approver

    # ------------------------------------------------------------------ checks (read GitHub, append to the log)

    def check(self, project: ProjectConfig, number: int) -> ApprovalCheckResult:
        refs = self._proposals.approval_refs(project.slug, number)
        current = next((ref for ref in refs if ref.is_current), None)
        if current is None:
            raise InputError(f"Issue #{number} has no AI proposal to approve yet. Analyze it first.")
        issue = self._github.get_issue(project.repository, number)
        comments = self._github.list_issue_comments(project.repository, number)
        verifications = verify_comments(comments, approver=self._approver, proposals=refs, issue_state=issue.state,
                                        issue_body_hash=issue.body_hash)
        previous = self._store.latest_per_comment(project.slug, number)
        records = changed_records(verifications, previous, issue_number=number, verified_at=self._clock())
        stored = self._store.add(project.slug, records)
        view = self._resolve(current, self._store.latest_per_comment(project.slug, number), current.proposal_id, issue)
        log.info("Approval check: %s (%d command(s), %d new record(s))", view.state, len(verifications), len(stored),
                 extra={"project": project.slug, "issue": number, "proposal_id": current.proposal_id})
        return ApprovalCheckResult(issue_number=number, view=view, commands_found=len(verifications),
                                   recorded=len(stored))

    def check_many(self, project: ProjectConfig, numbers: list[int]) -> BatchApprovalResult:
        """Check several Issues one after the other, within a time budget. A rate limit stops the batch."""
        result = BatchApprovalResult()
        started = self._monotonic()
        stop = False
        for number in numbers:
            if stop or self._monotonic() - started > BATCH_BUDGET_S:
                result.skipped.append(number)
                continue
            try:
                result.checked.append(self.check(project, number))
            except FactoryError as exc:
                result.failed.append((number, exc))
                stop = exc.code == "GITHUB_RATE_LIMITED"
        return result

    # ------------------------------------------------------------------ state (from the log and the Issue now)

    def view(self, project_slug: str, proposal: AnalysisProposal, issue: IssueSnapshot) -> ApprovalView | None:
        """The approval state of one proposal (current or earlier) of an Issue."""
        refs = self._proposals.approval_refs(project_slug, proposal.issue_number)
        ref = next((item for item in refs if item.proposal_id == proposal.proposal_id), None)
        if ref is None:
            return None
        current = next((item.proposal_id for item in refs if item.is_current), None)
        return self._resolve(ref, self._store.latest_per_comment(project_slug, proposal.issue_number), current, issue)

    def views_by_issue(self, project_slug: str, issues: list[IssueSnapshot]) -> dict[int, ApprovalView]:
        """The approval state of the current proposal of each listed Issue."""
        refs = {ref.issue_number: ref for ref in self._proposals.approval_refs(project_slug, current_only=True)}
        records: dict[int, list[ApprovalDecision]] = defaultdict(list)
        for record in self._store.latest_per_comment(project_slug):
            records[record.issue_number].append(record)
        views = {}
        for issue in issues:
            ref = refs.get(issue.number)
            if ref is not None:
                views[issue.number] = self._resolve(ref, records.get(issue.number, []), ref.proposal_id, issue)
        return views

    def _resolve(self, ref: ProposalRef, records: list[ApprovalDecision], current_id: str | None,
                 issue: IssueSnapshot) -> ApprovalView:
        return resolve(ref, records, approver=self._approver, current_proposal_id=current_id,
                       issue_state=issue.state, issue_body_hash=issue.body_hash)
