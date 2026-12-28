"""GitHub Project status (read-only): Status, Approval Type and Approval Decision of an Issue.

Project data needs GraphQL, and GraphQL needs a token that can read Projects (the classic `read:project`
scope). Without it everything else keeps working and the UI shows a clear "unavailable" message. Nothing
here can change a Project field.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

from ..domain.errors import FactoryError
from ..logging_setup import get_logger
from ..schemas.project import ProjectConfig
from ..schemas.project_status import (
    NOT_IN_PROJECT_MESSAGE,
    UNAVAILABLE_MESSAGE,
    ProjectAccessReport,
    ProjectBoard,
    ProjectInfo,
    ProjectItemStatus,
    ProjectStatusView,
    TokenAccess,
    TokenInfo,
)

log = get_logger("project_status")

CACHE_TTL_S = 300
READ_PROJECT_SCOPES = frozenset({"read:project", "project"})
# Classic scopes that allow changes somewhere on GitHub (the Factory never uses them).
WRITE_CAPABLE_SCOPES = frozenset({
    "repo", "public_repo", "project", "workflow", "delete_repo", "gist", "user", "codespace", "admin:org",
    "admin:repo_hook", "admin:org_hook", "admin:public_key", "admin:gpg_key", "admin:ssh_signing_key",
    "admin:enterprise",
})
NOT_CONFIGURED_MESSAGE = ("No GitHub Project is configured for this project. Add the Project URL in Settings "
                          "(for example https://github.com/users/<login>/projects/<number>).")
UNREPORTED_SCOPES_MESSAGE = ("GitHub does not report scopes for this token type, so Project access will be tried "
                             "on demand. Fine-grained tokens cannot read Projects owned by a user account.")
_UNAVAILABLE_CODES = frozenset({"GITHUB_SCOPE_MISSING", "GITHUB_TOKEN_REQUIRED", "GITHUB_AUTH_REQUIRED"})


class TokenInfoSource(Protocol):
    def token_info(self) -> TokenInfo: ...


class ProjectReader(Protocol):
    def issue_project_items(self, repository: str, number: int, board: ProjectBoard) -> list[ProjectItemStatus]: ...

    def project_items(self, board: ProjectBoard) -> list[ProjectItemStatus]: ...

    def project_fields(self, board: ProjectBoard) -> ProjectInfo: ...


@dataclass
class ProjectListStatus:
    """Project status for the Issues list: an overall state plus one view per Issue that is in the Project."""

    view: ProjectStatusView
    by_issue: dict[int, ProjectStatusView] = field(default_factory=dict)

    @property
    def available(self) -> bool:
        return self.view.state == "ok"

    def for_issue(self, number: int) -> ProjectStatusView:
        if not self.available:
            return self.view
        return self.by_issue.get(number) or ProjectStatusView(state="not_in_project", message=NOT_IN_PROJECT_MESSAGE,
                                                              board_url=self.view.board_url)


def write_capable(scopes: list[str]) -> list[str]:
    return sorted(scope for scope in scopes
                  if scope in WRITE_CAPABLE_SCOPES or scope.startswith(("write:", "admin:", "delete:")))


def assess_token(info: TokenInfo) -> TokenAccess:
    if not info.configured:
        return TokenAccess(info=info, can_read_projects=False, message=UNAVAILABLE_MESSAGE)
    if info.scopes is None:
        return TokenAccess(info=info, can_read_projects=None, message=UNREPORTED_SCOPES_MESSAGE)
    write = write_capable(info.scopes)
    warning = None
    if write:
        warning = (f"This token has write-capable scopes ({', '.join(write)}). The Factory never writes to GitHub "
                   "with this token, but a classic token with only read:project is recommended.")
    if READ_PROJECT_SCOPES & set(info.scopes):
        return TokenAccess(info=info, can_read_projects=True, write_scopes=write, warning=warning,
                           message="The token can read GitHub Projects (read:project).")
    return TokenAccess(info=info, can_read_projects=False, write_scopes=write, warning=warning,
                       message=UNAVAILABLE_MESSAGE)


class ProjectStatusService:
    def __init__(self, tokens: TokenInfoSource, graphql: ProjectReader | None, *, ttl_s: int = CACHE_TTL_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._tokens = tokens
        self._graphql = graphql
        self._ttl_s = ttl_s
        self._clock = clock
        self._cache: dict[Any, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ token

    def token_access(self, *, force: bool = False) -> TokenAccess:
        def load() -> TokenAccess:
            try:
                return assess_token(self._tokens.token_info())
            except FactoryError as exc:
                return TokenAccess(info=TokenInfo(configured=True, kind="unknown"), can_read_projects=False,
                                   message=f"The GitHub token could not be checked: {exc.message}")
        return self._cached(("token",), load, force=force)

    # ------------------------------------------------------------------ status

    def issue_status(self, project: ProjectConfig, number: int) -> ProjectStatusView:
        board = project.board
        unavailable = self._unavailable(board)
        if unavailable is not None:
            return unavailable

        def load() -> ProjectStatusView:
            items = self._graphql.issue_project_items(project.repository, number, board)
            match = next((item for item in items if _same_board(item, board)), None)
            if match is None:
                return ProjectStatusView(state="not_in_project", message=NOT_IN_PROJECT_MESSAGE, board_url=board.url,
                                         retrieved_at=_utcnow())
            return _ok_view(match, board)

        return self._guarded(("issue", board, project.repository.lower(), number), load, board)

    def list_statuses(self, project: ProjectConfig) -> ProjectListStatus:
        board = project.board
        unavailable = self._unavailable(board)
        if unavailable is not None:
            return ProjectListStatus(view=unavailable)
        repository = project.repository.lower()

        def load() -> ProjectListStatus:
            items = self._graphql.project_items(board)
            by_issue = {item.issue_number: _ok_view(item, board) for item in items
                        if item.issue_number and (item.repository or "").lower() == repository and not item.archived}
            title = next((item.project_title for item in items if item.project_title), None)
            return ProjectListStatus(view=ProjectStatusView(state="ok", board_url=board.url, project_title=title,
                                                            retrieved_at=_utcnow()), by_issue=by_issue)

        try:
            return self._cached(("list", board, repository), load)
        except FactoryError as exc:
            return ProjectListStatus(view=self._error_view(exc, board))

    def test_access(self, project: ProjectConfig) -> ProjectAccessReport:
        """Settings button: token type and scopes, Project title and whether the configured fields exist."""
        self.clear()
        access = self.token_access(force=True)
        board = project.board
        if board is None:
            return ProjectAccessReport(ok=False, access=access, message=NOT_CONFIGURED_MESSAGE)
        if access.can_read_projects is False or self._graphql is None:
            return ProjectAccessReport(ok=False, access=access, message=UNAVAILABLE_MESSAGE)
        try:
            info = self._graphql.project_fields(board)
        except FactoryError as exc:
            return ProjectAccessReport(ok=False, access=access,
                                       message=f"GitHub Project access failed: {exc.message} {exc.info.guidance}")
        names = {item.name for item in info.fields}
        missing = [name for name in board.field_names if name not in names]
        message = f"Read the GitHub Project \u201c{info.title}\u201d (number {info.number})."
        if missing:
            message += f" These configured fields were not found: {', '.join(missing)}."
        else:
            message += " All configured fields were found."
        return ProjectAccessReport(ok=not missing, access=access, message=message, project=info,
                                   missing_fields=missing)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    # ------------------------------------------------------------------ internals

    def _unavailable(self, board: ProjectBoard | None) -> ProjectStatusView | None:
        if board is None:
            return ProjectStatusView(state="not_configured", message=NOT_CONFIGURED_MESSAGE)
        if self._graphql is None or self.token_access().can_read_projects is False:
            return ProjectStatusView(state="unavailable", message=UNAVAILABLE_MESSAGE, board_url=board.url)
        return None

    def _guarded(self, key: Any, load: Callable[[], ProjectStatusView], board: ProjectBoard) -> ProjectStatusView:
        try:
            return self._cached(key, load)
        except FactoryError as exc:
            return self._error_view(exc, board)

    @staticmethod
    def _error_view(exc: FactoryError, board: ProjectBoard) -> ProjectStatusView:
        log.warning("Project status could not be read: %s", exc.message, extra={"error_code": exc.code,
                                                                                  "stage": "project_status"})
        if exc.code in _UNAVAILABLE_CODES:
            return ProjectStatusView(state="unavailable", message=UNAVAILABLE_MESSAGE, board_url=board.url)
        return ProjectStatusView(state="error", message=f"Project status could not be read: {exc.message}",
                                 board_url=board.url)

    def _cached(self, key: Any, load: Callable[[], Any], *, force: bool = False) -> Any:
        now = self._clock()
        if not force:
            with self._lock:
                hit = self._cache.get(key)
            if hit and hit[0] > now:
                return hit[1]
        value = load()
        with self._lock:
            self._cache[key] = (now + self._ttl_s, value)
        return value


def _same_board(item: ProjectItemStatus, board: ProjectBoard) -> bool:
    return item.project_number == board.number and (item.owner_login or "").lower() == board.owner_login.lower()


def _ok_view(item: ProjectItemStatus, board: ProjectBoard) -> ProjectStatusView:
    return ProjectStatusView(state="ok", board_url=item.project_url or board.url, project_title=item.project_title or None,
                             status=item.status, approval_type=item.approval_type,
                             approval_decision=item.approval_decision, retrieved_at=_utcnow())


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)
