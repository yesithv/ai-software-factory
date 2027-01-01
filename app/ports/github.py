"""GitHub ports.

`GitHubReader` and its extensions only read (GET/HEAD). `GitHubWriter` (Slice 9) is the only write path: a GitHub
App that mints a short-lived installation token and opens one pull request (to the development branch, or from it to
the stable branch in Slice 10), after the owner's confirm click.
"""

from __future__ import annotations

from typing import Mapping, Protocol

from ..schemas.approval import IssueComment
from ..schemas.evidence import GitHubItem, SearchResult, TimelineLinks
from ..schemas.issue import GitHubStatus, IssueListResult, IssueSnapshot
from ..schemas.promotion import CompareResult
from ..schemas.pull_request import AppInstallation, CheckRun, InstallationToken, PullRequestInfo


class GitHubReader(Protocol):
    provider_name: str

    @property
    def auth_mode(self) -> str:
        """`token` when a credential is configured, otherwise `anonymous`."""

    def list_open_issues(self, repository: str, *, force_refresh: bool = False) -> IssueListResult: ...

    def get_issue(self, repository: str, number: int) -> IssueSnapshot: ...

    def check_status(self, repository: str | None = None) -> GitHubStatus: ...

    def get_bot_user_id(self, app_slug: str) -> int: ...


class EvidenceReader(GitHubReader, Protocol):
    """Read-only evidence sources for the Evidence Check (search, timeline, commit-to-PR mapping)."""

    def search_issues(self, repository: str, query: str, *, per_page: int = 30) -> SearchResult: ...

    def issue_timeline(self, repository: str, number: int) -> TimelineLinks: ...

    def pulls_for_commit(self, repository: str, sha: str) -> list[GitHubItem]: ...

    def get_item(self, repository: str, number: int) -> GitHubItem: ...


class ApprovalReader(GitHubReader, Protocol):
    """Reads the Issue comments in which the owner approves, requests changes on or rejects a proposal."""

    def list_issue_comments(self, repository: str, number: int) -> list[IssueComment]: ...


class PullRequestReader(GitHubReader, Protocol):
    """Read-only views of pull requests, branches and check runs (Slice 9)."""

    def find_pull_requests(self, repository: str, head_owner: str, branch: str, *, base: str | None = None,
                           state: str = "all") -> list[PullRequestInfo]: ...

    def get_pull_request(self, repository: str, number: int) -> PullRequestInfo: ...

    def branch_exists(self, repository: str, branch: str) -> bool: ...

    def branch_sha(self, repository: str, branch: str) -> str | None: ...

    def check_runs(self, repository: str, sha: str) -> list[CheckRun]: ...


class PromotionReader(PullRequestReader, Protocol):
    """Read-only views for a promotion from the development branch to the stable branch (Slice 10)."""

    def compare(self, repository: str, base: str, head: str) -> CompareResult: ...

    def get_item(self, repository: str, number: int) -> GitHubItem: ...


class GitHubWriter(Protocol):
    """The GitHub App writer. Its HTTP allowlist is exactly: discovery GETs, POST access_tokens, POST pulls (head and
    base checked against the configured project: `factory/issue-<n>-<hash8>` → development branch, or development
    branch → stable branch). Merges, reviews, comments, labels, Project changes, PATCH, PUT and DELETE are impossible
    by construction."""

    @property
    def configured(self) -> bool: ...

    def discover(self, repository: str) -> AppInstallation: ...

    def mint_token(self, installation: AppInstallation, repository: str, *,
                   permissions: Mapping[str, str] | None = None) -> InstallationToken: ...

    def create_pull_request(self, repository: str, token: InstallationToken, *, head: str, base: str, title: str,
                            body: str) -> PullRequestInfo: ...
