"""Evidence Check data contracts: candidates retrieved from GitHub (read-only) and the retrieval result.

A candidate is never a confirmed duplicate or fix. It is a GitHub Issue or Pull Request that *may* be
related to the analyzed Issue, with the sources that surfaced it and a deterministic score.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

CandidateKind = Literal["issue", "pr"]
CandidateSource = Literal["keyword_search", "open_issue_list", "timeline", "closing_reference", "body_mention"]
EvidenceStatus = Literal["complete", "partial", "failed", "skipped"]

# GitHub's own links (Section 4.3): pinned to the top and shown as "Linked on GitHub" whatever the model says.
LINK_SOURCES: tuple[str, ...] = ("closing_reference", "timeline", "body_mention")
SOURCE_ORDER: tuple[str, ...] = ("closing_reference", "timeline", "body_mention", "keyword_search", "open_issue_list")

# Identifiers stored in `sources_searched`.
SEARCH_ISSUES = "issue_search"
SEARCH_MERGED_PRS = "merged_pr_search"
OPEN_ISSUE_LIST = "open_issue_list"
TIMELINE = "timeline"
BODY_MENTIONS = "body_mentions"
CLOSING_REFERENCES = "closing_references"


class GitHubItem(BaseModel):
    """An Issue or Pull Request as returned by GitHub, reduced to the fields the Evidence Check needs."""

    model_config = ConfigDict(frozen=True)

    repository: str
    number: int = Field(ge=1)
    kind: CandidateKind
    title: str
    body: str = ""
    state: str
    state_reason: str | None = None
    merged_at: datetime | None = None
    closed_at: datetime | None = None
    url: str
    labels: list[str] = Field(default_factory=list)


class SearchResult(BaseModel):
    query: str
    items: list[GitHubItem]
    total_count: int = 0
    incomplete_results: bool = False
    from_cache: bool = False


class TimelineLinks(BaseModel):
    """Links that GitHub itself reports on an Issue's timeline (same repository only)."""

    cross_references: list[GitHubItem] = Field(default_factory=list)
    closing_commits: list[str] = Field(default_factory=list)


class EvidenceQuery(BaseModel):
    """An exact search query sent to GitHub, kept for audit."""

    source: str
    query: str
    total_count: int | None = None
    returned: int = 0
    incomplete_results: bool = False
    from_cache: bool = False
    error_code: str | None = None


class EvidenceCandidate(BaseModel):
    number: int = Field(ge=1)
    kind: CandidateKind
    title: str
    state: str
    state_reason: str | None = None
    merged_at: datetime | None = None
    closed_at: datetime | None = None
    url: str
    labels: list[str] = Field(default_factory=list)
    excerpt: str = ""
    sources: list[CandidateSource] = Field(default_factory=list)
    score: float = 0.0
    retrieved_at: datetime
    sent_to_model: bool = False

    @property
    def is_linked(self) -> bool:
        return any(source in LINK_SOURCES for source in self.sources)

    @property
    def is_merged_pr(self) -> bool:
        return self.kind == "pr" and self.merged_at is not None

    @property
    def is_completed_issue(self) -> bool:
        return self.kind == "issue" and self.state == "closed" and self.state_reason == "completed"


class RetrievalResult(BaseModel):
    status: EvidenceStatus
    terms: list[str] = Field(default_factory=list)
    queries: list[EvidenceQuery] = Field(default_factory=list)
    sources_searched: list[str] = Field(default_factory=list)
    candidates: list[EvidenceCandidate] = Field(default_factory=list)
    messages: list[str] = Field(default_factory=list)
    error_code: str | None = None
    retrieved_at: datetime
    duration_ms: int = 0
    dropped_count: int = 0

    @property
    def for_model(self) -> list[EvidenceCandidate]:
        return [candidate for candidate in self.candidates if candidate.sent_to_model]
