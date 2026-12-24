"""Issue-related data contracts (read from GitHub; never modified by the Factory)."""

from __future__ import annotations

import hashlib
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


def compute_issue_hash(title: str, body: str) -> str:
    """Stable SHA-256 of the issue title and body (line endings normalized)."""
    normalized = f"{title.strip()}\n\n{(body or '').replace(chr(13) + chr(10), chr(10)).strip()}"
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class IssueSnapshot(BaseModel):
    """An immutable copy of a GitHub Issue as retrieved at `retrieved_at`."""

    model_config = ConfigDict(frozen=True)

    repository: str
    number: int = Field(ge=1)
    title: str
    body: str = ""
    url: str
    labels: list[str] = Field(default_factory=list)
    state: str
    author: str | None = None
    comments: int = 0
    created_at: datetime | None = None
    updated_at: datetime
    retrieved_at: datetime
    source_id: str

    @property
    def body_hash(self) -> str:
        return compute_issue_hash(self.title, self.body)


class RateLimitInfo(BaseModel):
    limit: int | None = None
    remaining: int | None = None
    reset_at: datetime | None = None


class IssueListResult(BaseModel):
    repository: str
    issues: list[IssueSnapshot]
    fetched_at: datetime
    from_cache: bool = False
    truncated: bool = False
    auth_mode: str
    rate_limit: RateLimitInfo | None = None


class RepositoryInfo(BaseModel):
    full_name: str
    html_url: str
    private: bool
    default_branch: str | None = None
    has_issues: bool = True


class GitHubStatus(BaseModel):
    ok: bool
    auth_mode: str
    authenticated_as: str | None = None
    rate_limit: RateLimitInfo | None = None
    repository: RepositoryInfo | None = None
    error_code: str | None = None
    message: str
