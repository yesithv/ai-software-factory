"""Approval Gate contracts.

The owner approves, requests changes on or rejects one exact proposal version by writing a command in a comment on
the GitHub Issue. The Factory only reads those comments and records what it verified; it never writes to GitHub.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

Decision = Literal["approved", "changes_requested", "rejected"]
DecisionResult = Literal["accepted", "ignored"]
ApprovalState = Literal["pending", "approved", "changes_requested", "rejected", "superseded", "stale"]

APPROVAL_HASH_LENGTH = 12

COMMANDS: dict[str, Decision] = {"approve": "approved", "changes": "changes_requested", "reject": "rejected"}
DECISION_LABELS: dict[str, str] = {
    "approved": "Approved",
    "changes_requested": "Changes requested",
    "rejected": "Rejected",
}
# Label and badge tone of each proposal state.
STATE_LABELS: dict[str, tuple[str, str]] = {
    "pending": ("Pending approval", "warning"),
    "approved": ("Approved", "success"),
    "changes_requested": ("Changes requested", "warning"),
    "rejected": ("Rejected", "danger"),
    "superseded": ("Superseded", "neutral"),
    "stale": ("Stale", "warning"),
}
# Why a command was ignored (stored as a code; the text is shown in the UI).
IGNORE_REASONS: dict[str, str] = {
    "wrong_author": "Not written by the approver.",
    "not_a_user": "Written by a bot or app account, not by a person.",
    "edited": "The comment was edited after it was posted. Post a new comment instead of editing.",
    "unknown_hash": "The hash does not match any proposal for this Issue.",
    "superseded": "The proposal was replaced by a newer analysis.",
    "before_proposal": "The comment is older than the proposal.",
    "stale": "The Issue was edited or closed after the analysis.",
    "removed": "The comment was deleted or no longer contains a command.",
}


def compute_approval_hash(*, repository: str, issue_number: int, proposal_id: str, proposal_version: str,
                          prompt_version: str, issue_title: str, issue_body: str | None) -> str:
    """First 12 hex characters of SHA-256 over canonical JSON of the exact proposal version.

    `proposal_version` is the proposal's existing content hash (SHA-256 of its payload), reused instead of
    re-serializing the payload, so stored proposals never need to change.
    """
    canonical = json.dumps(
        {
            "repository": repository,
            "issue_number": issue_number,
            "proposal_id": proposal_id,
            "proposal_version": proposal_version,
            "prompt_version": prompt_version,
            "issue_title": issue_title,
            "issue_body": issue_body,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:APPROVAL_HASH_LENGTH]


class IssueComment(BaseModel):
    """A comment on a GitHub Issue, as read from the REST API."""

    model_config = ConfigDict(frozen=True)

    id: int
    author_login: str | None = None
    author_type: str | None = None
    body: str = ""
    created_at: datetime
    updated_at: datetime
    url: str

    @property
    def edited(self) -> bool:
        return self.updated_at != self.created_at


@dataclass(frozen=True)
class ProposalRef:
    """What the Approval Gate needs to know about one stored proposal."""

    proposal_id: str
    issue_number: int
    approval_hash: str
    proposal_version: str
    issue_body_hash: str
    created_at: datetime
    is_current: bool


class ApprovalDecision(BaseModel):
    """One verified command (append-only). The latest record per comment is the one that counts."""

    id: int | None = None
    issue_number: int
    proposal_id: str | None = None
    proposal_version: str | None = None
    approval_hash: str
    decision: Decision
    note: str = ""
    actor_login: str | None = None
    actor_type: str | None = None
    comment_id: int
    comment_url: str
    comment_created_at: datetime
    verified_at: datetime
    result: DecisionResult
    reason: str | None = None

    @property
    def accepted(self) -> bool:
        return self.result == "accepted"

    @property
    def decision_label(self) -> str:
        return DECISION_LABELS[self.decision]

    @property
    def reason_text(self) -> str:
        return IGNORE_REASONS.get(self.reason or "", "")

    def same_outcome(self, other: "ApprovalDecision") -> bool:
        """True when a new verification would only repeat this record."""
        fields = ("proposal_id", "proposal_version", "approval_hash", "decision", "note", "actor_login", "result",
                  "reason")
        return all(getattr(self, name) == getattr(other, name) for name in fields)
