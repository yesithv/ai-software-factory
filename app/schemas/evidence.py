"""Evidence Check data contracts: candidates retrieved from GitHub (read-only) and the retrieval result.

A candidate is never a confirmed duplicate or fix. It is a GitHub Issue or Pull Request that *may* be
related to the analyzed Issue, with the sources that surfaced it and a deterministic score.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

CandidateKind = Literal["issue", "pr"]
CandidateSource = Literal["keyword_search", "open_issue_list", "timeline", "closing_reference", "body_mention"]
EvidenceStatus = Literal["complete", "partial", "failed", "skipped"]
Relation = Literal["possible_duplicate", "possibly_resolved_by", "related", "not_related"]
Uncertainty = Literal["low", "medium", "high"]
MAX_REASON_CHARS = 300
MAX_QUOTE_CHARS = 300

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
    # Filled by the assessment step and then only removed or downgraded by deterministic validation.
    relation: Relation | None = None
    reason: str = ""
    quote_from_target: str = ""
    quote_from_candidate: str = ""
    validation_flags: list[str] = Field(default_factory=list)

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


# ------------------------------------------------------------------------------------- assessment (LLM)


def _clip(value: object, limit: int) -> object:
    return value[:limit] if isinstance(value, str) else value


class ModelCandidateAssessment(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    id: str = Field(min_length=1, max_length=10)
    relation: Relation
    reason: str = ""
    quote_from_target: str = ""
    quote_from_candidate: str = ""

    @field_validator("reason", mode="before")
    @classmethod
    def _limit_reason(cls, value: object) -> object:
        return _clip(value, MAX_REASON_CHARS)

    @field_validator("quote_from_target", "quote_from_candidate", mode="before")
    @classmethod
    def _limit_quotes(cls, value: object) -> object:
        return _clip(value, MAX_QUOTE_CHARS)


class ModelEvidenceAssessment(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    assessments: list[ModelCandidateAssessment]
    note: str = ""
    uncertainty: Uncertainty = "high"

    @field_validator("note", mode="before")
    @classmethod
    def _limit_note(cls, value: object) -> object:
        return _clip(value, 500)


def assessment_output_schema(ids: list[str]) -> dict:
    """JSON schema for Ollama structured output: one assessment per candidate ID shown to the model."""
    item = {
        "type": "object",
        "properties": {
            "id": {"type": "string", "enum": ids},
            "relation": {"type": "string", "enum": ["possible_duplicate", "possibly_resolved_by", "related",
                                                    "not_related"]},
            "reason": {"type": "string"},
            "quote_from_target": {"type": "string"},
            "quote_from_candidate": {"type": "string"},
        },
        "required": ["id", "relation", "reason", "quote_from_target", "quote_from_candidate"],
    }
    return {
        "type": "object",
        "properties": {
            "assessments": {"type": "array", "items": item, "minItems": len(ids), "maxItems": len(ids)},
            "note": {"type": "string"},
            "uncertainty": {"type": "string", "enum": ["low", "medium", "high"]},
        },
        "required": ["assessments", "note", "uncertainty"],
    }


class EvidenceCheck(BaseModel):
    """One Evidence Check of one Issue: retrieval, assessment and validation (immutable once stored)."""

    id: int | None = None
    project_slug: str
    repository: str
    issue_number: int
    proposal_id: str | None = None
    run_id: int | None = None
    status: EvidenceStatus
    prompt_version: str | None = None
    model: str | None = None
    terms: list[str] = Field(default_factory=list)
    queries: list[EvidenceQuery] = Field(default_factory=list)
    sources_searched: list[str] = Field(default_factory=list)
    candidates: list[EvidenceCandidate] = Field(default_factory=list)
    note: str = ""
    uncertainty: Uncertainty | None = None
    messages: list[str] = Field(default_factory=list)
    error_code: str | None = None
    error_message: str | None = None
    raw_model_output: str | None = None
    started_at: datetime
    finished_at: datetime
    retrieval_ms: int = 0
    assessment_ms: int = 0
    attempts: int = 0
    dropped_for_context: int = 0
    created_at: datetime | None = None

    @property
    def duration_ms(self) -> int:
        return int((self.finished_at - self.started_at).total_seconds() * 1000)

    @property
    def linked(self) -> list[EvidenceCandidate]:
        return [c for c in self.candidates if c.is_linked]

    def group(self, relation: str) -> list[EvidenceCandidate]:
        """Candidates in a relation group (GitHub links are shown in their own group instead)."""
        return [c for c in self.candidates if not c.is_linked and c.relation == relation]

    @property
    def not_assessed(self) -> list[EvidenceCandidate]:
        return [c for c in self.candidates if not c.is_linked and c.relation is None]

    @property
    def has_possible_duplicates(self) -> bool:
        return any(c.relation == "possible_duplicate" for c in self.candidates)

    @property
    def has_possible_resolution(self) -> bool:
        return any(c.relation == "possibly_resolved_by" for c in self.candidates)

    @property
    def has_candidates(self) -> bool:
        return any(c.is_linked or c.relation in {"possible_duplicate", "possibly_resolved_by", "related"}
                   for c in self.candidates)
