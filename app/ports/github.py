"""GitHub ports.

v0.1 only needs read access. Write operations (proposal comments, project field updates) are
planned for v0.2 behind a separate, explicitly confirmed workflow; no writer adapter exists yet.
"""

from __future__ import annotations

from typing import Protocol

from ..schemas.issue import GitHubStatus, IssueListResult, IssueSnapshot


class GitHubReader(Protocol):
    provider_name: str

    @property
    def auth_mode(self) -> str:
        """`token` when a credential is configured, otherwise `anonymous`."""

    def list_open_issues(self, repository: str, *, force_refresh: bool = False) -> IssueListResult: ...

    def get_issue(self, repository: str, number: int) -> IssueSnapshot: ...

    def check_status(self, repository: str | None = None) -> GitHubStatus: ...


class GitHubWriter(Protocol):
    """Planned for v0.2 (not implemented in v0.1).

    Every write will require an explicit user confirmation in the UI, an idempotency marker and,
    for approvals, verification of the authenticated actor and the exact proposal version.
    """

    def publish_proposal_comment(self, repository: str, number: int, body: str, idempotency_key: str) -> str: ...
