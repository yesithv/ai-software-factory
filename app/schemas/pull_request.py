"""Pull request contracts (Slice 9): the GitHub App installation, pull requests and check runs read from GitHub,
pull request readiness and the stored record of a `pull_request` run."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

PullRequestState = Literal["open", "closed", "merged"]
ReadinessLevel = Literal["ok", "warn", "fail"]
PR_STATE_LABELS = {"open": ("Open", "info"), "closed": ("Closed", "neutral"), "merged": ("Merged", "success")}
# The permissions the App needs; any other permission besides metadata (mandatory, read-only) is a warning.
REQUIRED_PERMISSIONS = ("contents", "pull_requests")
EXPECTED_PERMISSIONS = frozenset({"metadata", *REQUIRED_PERMISSIONS})


@dataclass(frozen=True)
class AppInstallation:
    """What GitHub reports about the App and its installation on one repository (all read with GET requests)."""

    slug: str
    bot_user_id: int
    installation_id: int
    permissions: dict[str, str]
    repository_selection: str

    @property
    def bot_login(self) -> str:
        return f"{self.slug}[bot]"

    @property
    def bot_email(self) -> str:
        # The bot *user* ID (from GET /users/<slug>[bot]), not the App ID.
        return f"{self.bot_user_id}+{self.slug}[bot]@users.noreply.github.com"


@dataclass(frozen=True)
class InstallationToken:
    repository: str
    value: str = field(repr=False)


class CheckRun(BaseModel):
    name: str
    status: str
    conclusion: str | None = None
    url: str | None = None

    @property
    def label(self) -> tuple[str, str]:
        if self.status != "completed":
            return (self.status.replace("_", " ").capitalize(), "info")
        tone = {"success": "success", "neutral": "neutral", "skipped": "neutral"}.get(self.conclusion or "", "danger")
        return ((self.conclusion or "completed").replace("_", " ").capitalize(), tone)


class PullRequestInfo(BaseModel):
    number: int
    url: str
    state: PullRequestState
    head_ref: str
    head_sha: str
    base_ref: str
    merged_at: datetime | None = None
    author_login: str | None = None


@dataclass(frozen=True)
class ReadinessItem:
    name: str
    level: ReadinessLevel
    text: str


@dataclass(frozen=True)
class PullRequestReadiness:
    items: list[ReadinessItem]
    checked_at: datetime
    installation: AppInstallation | None = None
    key_path: str | None = None

    @property
    def ok(self) -> bool:
        return not any(item.level == "fail" for item in self.items)

    @property
    def warnings(self) -> list[ReadinessItem]:
        return [item for item in self.items if item.level == "warn"]

    @property
    def reason(self) -> str:
        return " ".join(item.text for item in self.items if item.level == "fail")

    @property
    def label(self) -> tuple[str, str]:
        if not self.ok:
            return ("Not ready", "danger")
        return ("Ready with warnings", "warning") if self.warnings else ("Ready", "success")


@dataclass
class PullRequestContent:
    title: str
    body: str
    commit_message: str
    truncated: bool = False
    warnings: list[str] = field(default_factory=list)


class PullRequestRecord(BaseModel):
    run_id: int
    development_run_id: int
    approval_hash: str
    branch: str
    base_branch: str
    base_sha: str
    diff_sha256: str
    title: str
    bot_login: str | None = None
    result: str = "pending"
    number: int | None = None
    url: str | None = None
    head_sha: str | None = None
    pushed: bool = False
    state: PullRequestState | None = None
    merged_at: datetime | None = None
    check_runs: list[CheckRun] = Field(default_factory=list)
    status_checked_at: datetime | None = None
    warnings: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    @property
    def is_recorded(self) -> bool:
        return self.number is not None

    @property
    def state_label(self) -> tuple[str, str]:
        return PR_STATE_LABELS.get(self.state or "open", ("Open", "info"))
