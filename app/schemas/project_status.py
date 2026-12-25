"""GitHub Project (v2) status contracts. The Factory only reads Project data; it never changes a field."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

OwnerType = Literal["user", "organization"]
TokenKind = Literal["none", "classic", "fine_grained", "oauth", "app", "unknown"]
ProjectStatusState = Literal["ok", "not_in_project", "unavailable", "not_configured", "error"]

DEFAULT_STATUS_FIELD = "Status"
DEFAULT_APPROVAL_TYPE_FIELD = "Approval Type"
DEFAULT_APPROVAL_DECISION_FIELD = "Approval Decision"

PROJECT_URL_RE = re.compile(
    r"^https://github\.com/(users|orgs)/([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/projects/(\d{1,9})(?:/views/\d{1,9})?/?$"
)
UNAVAILABLE_MESSAGE = "Project status unavailable: a GitHub token with read:project is required."
NOT_IN_PROJECT_MESSAGE = "Not in project"


def parse_project_url(url: str | None) -> tuple[OwnerType, str, int] | None:
    """Owner type, owner login and Project number from a GitHub Project URL, or None."""
    match = PROJECT_URL_RE.match((url or "").strip())
    if not match:
        return None
    kind, login, number = match.groups()
    return ("user" if kind == "users" else "organization"), login, int(number)


def token_kind(token: str | None) -> TokenKind:
    """Token type from its documented prefix (the value itself is never stored or shown)."""
    if not token:
        return "none"
    if token.startswith("ghp_"):
        return "classic"
    if token.startswith("github_pat_"):
        return "fine_grained"
    if token.startswith("gho_"):
        return "oauth"
    if token.startswith(("ghu_", "ghs_")):
        return "app"
    return "unknown"


TOKEN_KIND_LABELS: dict[str, str] = {
    "none": "No token",
    "classic": "Classic personal access token",
    "fine_grained": "Fine-grained personal access token",
    "oauth": "OAuth app token",
    "app": "GitHub App token",
    "unknown": "Unrecognized token type",
}


class ProjectBoard(BaseModel):
    """Where to read Project status: owner, Project number and the single-select field names."""

    model_config = ConfigDict(frozen=True)

    owner_type: OwnerType
    owner_login: str
    number: int = Field(ge=1)
    status_field: str = DEFAULT_STATUS_FIELD
    approval_type_field: str = DEFAULT_APPROVAL_TYPE_FIELD
    approval_decision_field: str = DEFAULT_APPROVAL_DECISION_FIELD

    @property
    def url(self) -> str:
        return f"https://github.com/{'users' if self.owner_type == 'user' else 'orgs'}/{self.owner_login}/projects/{self.number}"

    @property
    def field_names(self) -> tuple[str, str, str]:
        return self.status_field, self.approval_type_field, self.approval_decision_field


class TokenInfo(BaseModel):
    configured: bool
    kind: TokenKind = "none"
    scopes: list[str] | None = None  # None when GitHub does not report scopes (fine-grained and app tokens)
    login: str | None = None


class ProjectItemStatus(BaseModel):
    project_number: int
    project_title: str = ""
    project_url: str = ""
    owner_login: str | None = None
    repository: str | None = None
    issue_number: int | None = None
    status: str | None = None
    approval_type: str | None = None
    approval_decision: str | None = None
    archived: bool = False


class ProjectFieldInfo(BaseModel):
    name: str
    data_type: str


class ProjectInfo(BaseModel):
    number: int
    title: str
    url: str
    closed: bool = False
    fields: list[ProjectFieldInfo] = Field(default_factory=list)


class ProjectStatusView(BaseModel):
    """What the UI shows for one Issue."""

    state: ProjectStatusState
    message: str = ""
    board_url: str | None = None
    project_title: str | None = None
    status: str | None = None
    approval_type: str | None = None
    approval_decision: str | None = None
    retrieved_at: datetime | None = None


class TokenAccess(BaseModel):
    info: TokenInfo
    can_read_projects: bool | None  # None: unknown until GitHub is asked (token without reported scopes)
    write_scopes: list[str] = Field(default_factory=list)
    message: str = ""
    warning: str | None = None

    @property
    def kind_label(self) -> str:
        return TOKEN_KIND_LABELS[self.info.kind]


class ProjectAccessReport(BaseModel):
    """Result of the Settings "Test GitHub Project access" button (never includes the token value)."""

    ok: bool
    access: TokenAccess
    message: str
    project: ProjectInfo | None = None
    missing_fields: list[str] = Field(default_factory=list)
