"""GitHub ports.

The Factory only reads from GitHub. Write operations (proposal comments, project field updates) are
planned for later slices behind a separate, explicitly confirmed workflow; no writer adapter exists yet.
"""

from __future__ import annotations

from typing import Protocol

from ..schemas.approval import IssueComment
from ..schemas.evidence import GitHubItem, SearchResult, TimelineLinks
from ..schemas.issue import GitHubStatus, IssueListResult, IssueSnapshot


class GitHubReader(Protocol):
    provider_name: str

    @property
    def auth_mode(self) -> str:
        """`token` when a credential is configured, otherwise `anonymous`."""

    def list_open_issues(self, repository: str, *, force_refresh: bool = False) -> IssueListResult: ...

    def get_issue(self, repository: str, number: int) -> IssueSnapshot: ...

    def check_status(self, repository: str | None = None) -> GitHubStatus: ...


class EvidenceReader(GitHubReader, Protocol):
    """Read-only evidence sources for the Evidence Check (search, timeline, commit-to-PR mapping)."""

    def search_issues(self, repository: str, query: str, *, per_page: int = 30) -> SearchResult: ...

    def issue_timeline(self, repository: str, number: int) -> TimelineLinks: ...

    def pulls_for_commit(self, repository: str, sha: str) -> list[GitHubItem]: ...

    def get_item(self, repository: str, number: int) -> GitHubItem: ...


class ApprovalReader(GitHubReader, Protocol):
    """Reads the Issue comments in which the owner approves, requests changes on or rejects a proposal."""

    def list_issue_comments(self, repository: str, number: int) -> list[IssueComment]: ...


class GitHubWriter(Protocol):
    """Planned for v0.2 (not implemented in v0.1).

    Every write will require an explicit user confirmation in the UI, an idempotency marker and,
    for approvals, verification of the authenticated actor and the exact proposal version.
    """

    def publish_proposal_comment(self, repository: str, number: int, body: str, idempotency_key: str) -> str: ...
