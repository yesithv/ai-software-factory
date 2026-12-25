"""Approval Gate rules (pure functions, no I/O).

- `parse_command` finds the first command line of a comment (`/approve`, `/changes`, `/reject`), skipping quoted
  lines (`>`) and fenced code blocks.
- `verify` applies the verification rules to one command; anything that fails is ignored with a reason.
- `resolve` turns the stored decisions into the state of one proposal. It fails closed: the proposal is only
  Approved while it is the current proposal, the Issue is open and unchanged, and the latest valid decision of the
  approver approves its exact hash.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from ..schemas.approval import (
    COMMANDS,
    IGNORE_REASONS,
    STATE_LABELS,
    ApprovalDecision,
    ApprovalState,
    Decision,
    DecisionResult,
    IssueComment,
    ProposalRef,
)

COMMAND_RE = re.compile(r"^\s*/(approve|changes|reject)(?:\s+(.*))?$", re.IGNORECASE)
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
MAX_HASH_CHARS = 64
MAX_NOTE_CHARS = 1000
COMMAND_WORDS = {decision: word for word, decision in COMMANDS.items()}


@dataclass(frozen=True)
class ParsedCommand:
    decision: Decision
    approval_hash: str
    note: str = ""


def parse_command(body: str | None) -> ParsedCommand | None:
    """The first command line of a comment, or None. Commands are case-insensitive; the hash is kept as written."""
    fence: str | None = None
    for line in (body or "").splitlines():
        if fence is not None:
            stripped = line.strip()
            if stripped.startswith(fence) and set(stripped) == {fence[0]}:
                fence = None
            continue
        opening = FENCE_RE.match(line)
        if opening:
            fence = opening.group(1)
            continue
        if line.lstrip().startswith(">"):
            continue
        match = COMMAND_RE.match(line)
        if match is None:
            continue
        decision = COMMANDS[match.group(1).lower()]
        parts = (match.group(2) or "").split(maxsplit=1)
        approval_hash = parts[0][:MAX_HASH_CHARS] if parts else ""
        note = parts[1].strip()[:MAX_NOTE_CHARS] if len(parts) > 1 and decision != "approved" else ""
        return ParsedCommand(decision=decision, approval_hash=approval_hash, note=note)
    return None


def is_stale(proposal: ProposalRef, issue_state: str, issue_body_hash: str) -> bool:
    """The Issue was closed, or its title or body changed after the analysis."""
    return issue_state != "open" or issue_body_hash != proposal.issue_body_hash


@dataclass(frozen=True)
class Verification:
    comment: IssueComment
    command: ParsedCommand
    result: DecisionResult
    reason: str | None = None
    proposal: ProposalRef | None = None

    def to_decision(self, issue_number: int, verified_at: datetime) -> ApprovalDecision:
        return ApprovalDecision(
            issue_number=issue_number,
            proposal_id=self.proposal.proposal_id if self.proposal else None,
            proposal_version=self.proposal.proposal_version if self.proposal else None,
            approval_hash=self.command.approval_hash,
            decision=self.command.decision,
            note=self.command.note,
            actor_login=self.comment.author_login,
            actor_type=self.comment.author_type,
            comment_id=self.comment.id,
            comment_url=self.comment.url,
            comment_created_at=self.comment.created_at,
            verified_at=verified_at,
            result=self.result,
            reason=self.reason,
        )


def is_approver(login: str | None, approver: str) -> bool:
    return bool(login) and login.casefold() == approver.casefold()


def verify(comment: IssueComment, command: ParsedCommand, *, approver: str, proposals: list[ProposalRef],
           issue_state: str, issue_body_hash: str) -> Verification:
    """Apply the verification rules in order; the first failing rule is the reason the command is ignored."""

    def ignored(reason: str, proposal: ProposalRef | None = None) -> Verification:
        return Verification(comment, command, "ignored", reason, proposal)

    if comment.author_type != "User":
        return ignored("not_a_user")
    if not is_approver(comment.author_login, approver):
        return ignored("wrong_author")
    if comment.edited:
        return ignored("edited")
    matches = [proposal for proposal in proposals if proposal.approval_hash == command.approval_hash]
    if len(matches) != 1:
        return ignored("unknown_hash")
    proposal = matches[0]
    if not proposal.is_current:
        return ignored("superseded", proposal)
    if comment.created_at <= proposal.created_at:
        return ignored("before_proposal", proposal)
    if is_stale(proposal, issue_state, issue_body_hash):
        return ignored("stale", proposal)
    return Verification(comment, command, "accepted", None, proposal)


def verify_comments(comments: list[IssueComment], *, approver: str, proposals: list[ProposalRef], issue_state: str,
                    issue_body_hash: str) -> list[Verification]:
    """Every comment that contains a command, oldest first."""
    found = []
    for comment in sorted(comments, key=lambda item: (item.created_at, item.id)):
        command = parse_command(comment.body)
        if command is not None:
            found.append(verify(comment, command, approver=approver, proposals=proposals, issue_state=issue_state,
                                issue_body_hash=issue_body_hash))
    return found


def changed_records(verifications: list[Verification], previous: list[ApprovalDecision], *, issue_number: int,
                    verified_at: datetime) -> list[ApprovalDecision]:
    """New append-only records: a command seen for the first time or with a different outcome, and earlier
    commands whose comment was deleted or no longer contains a command."""
    latest = {record.comment_id: record for record in previous}
    records: list[ApprovalDecision] = []
    seen: set[int] = set()
    for verification in verifications:
        record = verification.to_decision(issue_number, verified_at)
        seen.add(record.comment_id)
        old = latest.get(record.comment_id)
        if old is None or not old.same_outcome(record):
            records.append(record)
    for comment_id, old in latest.items():
        if comment_id not in seen and old.reason != "removed":
            records.append(old.model_copy(update={"id": None, "result": "ignored", "reason": "removed",
                                                  "verified_at": verified_at}))
    return records


# ---------------------------------------------------------------- proposal state

EntryStatus = Literal["counts", "overridden", "ignored"]


@dataclass(frozen=True)
class ApprovalEntry:
    """A stored command as it applies now: the decision that counts, an earlier overridden one, or ignored."""

    record: ApprovalDecision
    status: EntryStatus
    reason: str | None = None

    @property
    def reason_text(self) -> str:
        return IGNORE_REASONS.get(self.reason or "", "")

    @property
    def command_text(self) -> str:
        return f"/{COMMAND_WORDS[self.record.decision]} {self.record.approval_hash}".rstrip()


@dataclass(frozen=True)
class ApprovalCommand:
    label: str
    text: str


@dataclass(frozen=True)
class ApprovalView:
    proposal: ProposalRef
    state: ApprovalState
    approver: str
    decision: ApprovalDecision | None = None
    entries: list[ApprovalEntry] = field(default_factory=list)

    @property
    def label(self) -> str:
        return STATE_LABELS[self.state][0]

    @property
    def tone(self) -> str:
        return STATE_LABELS[self.state][1]

    @property
    def is_approved(self) -> bool:
        return self.state == "approved"

    @property
    def accepts_commands(self) -> bool:
        """A new command can still change this proposal's state."""
        return self.state not in {"superseded", "stale"}

    @property
    def approval_hash(self) -> str:
        return self.proposal.approval_hash

    @property
    def commands(self) -> list[ApprovalCommand]:
        hash_ = self.proposal.approval_hash
        return [
            ApprovalCommand("Approve", f"/approve {hash_}"),
            ApprovalCommand("Request changes", f"/changes {hash_} <reason>"),
            ApprovalCommand("Reject", f"/reject {hash_} <reason>"),
        ]

    @property
    def ignored(self) -> list[ApprovalEntry]:
        return [entry for entry in self.entries if entry.status == "ignored"]

    @property
    def overridden(self) -> list[ApprovalEntry]:
        return [entry for entry in self.entries if entry.status == "overridden"]


def resolve(proposal: ProposalRef, records: list[ApprovalDecision], *, approver: str, current_proposal_id: str | None,
            issue_state: str, issue_body_hash: str) -> ApprovalView:
    """The state of `proposal` from the latest record of each comment and the Issue as it is now."""
    stale = is_stale(proposal, issue_state, issue_body_hash)
    entries: list[ApprovalEntry] = []
    valid: list[ApprovalDecision] = []
    for record in records:
        if not record.accepted:
            entries.append(ApprovalEntry(record, "ignored", record.reason))
        elif record.proposal_id != proposal.proposal_id:
            if record.proposal_id != current_proposal_id:
                entries.append(ApprovalEntry(record, "ignored", "superseded"))
            # otherwise it is a decision on the current proposal, shown on that proposal's page
        elif not proposal.is_current:
            entries.append(ApprovalEntry(record, "ignored", "superseded"))
        elif stale:
            entries.append(ApprovalEntry(record, "ignored", "stale"))
        elif not is_approver(record.actor_login, approver):
            entries.append(ApprovalEntry(record, "ignored", "wrong_author"))  # the approver setting changed
        elif record.approval_hash != proposal.approval_hash:
            entries.append(ApprovalEntry(record, "ignored", "unknown_hash"))
        else:
            valid.append(record)
    winner = max(valid, key=lambda record: (record.comment_created_at, record.comment_id), default=None)
    entries += [ApprovalEntry(record, "counts" if record is winner else "overridden") for record in valid]
    entries.sort(key=lambda entry: (entry.record.comment_created_at, entry.record.comment_id), reverse=True)

    if not proposal.is_current:
        state: ApprovalState = "superseded"
    elif stale:
        state = "stale"
    elif winner is not None:
        state = winner.decision
    else:
        state = "pending"
    return ApprovalView(proposal=proposal, state=state, approver=approver, decision=winner, entries=entries)
