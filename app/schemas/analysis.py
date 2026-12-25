"""Analysis contracts.

`ModelAnalysis` is the structure the LLM must return (its JSON schema is sent to the provider).
`AnalysisProposal` is the validated, post-processed result shown to humans. A proposal is never a
confirmed requirement: in v0.1 its approval status is always `pending` and approvals happen in GitHub.
"""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Classification = Literal["bug", "feature", "story", "task", "unknown"]
Confidence = Literal["low", "medium", "high"]
Recommendation = Literal["ready_for_human_review", "needs_clarification", "possible_duplicate", "not_actionable"]
QuoteStatus = Literal["verified", "approximate", "not_found"]
ApprovalStatus = Literal["pending"]
AnalysisStatus = Literal["current", "superseded"]

LIST_LIMITS: dict[str, int] = {
    "observed_facts": 10,
    "constraints": 8,
    "missing_information": 10,
    "suggested_acceptance_criteria": 10,
    "questions": 8,
    "assumptions": 8,
    "duplicate_candidates": 5,
    "resolved_candidates": 5,
}

CLASSIFICATION_LABELS = {"bug": "Bug", "feature": "Feature", "story": "Story", "task": "Task", "unknown": "Unknown"}
RECOMMENDATION_LABELS = {
    "ready_for_human_review": "Ready for human review",
    "needs_clarification": "Needs clarification",
    "possible_duplicate": "Possible duplicate",
    "not_actionable": "Not actionable",
}


def _clean_text(value: Any) -> Any:
    return " ".join(value.split()) if isinstance(value, str) else value


class _ModelPart(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class ModelFact(_ModelPart):
    statement: str = Field(min_length=1, description="What the issue explicitly states, in English.")
    source_quote: str = Field(min_length=1, description="Exact text copied from the issue, original language.")


class ModelConstraint(_ModelPart):
    quote: str = Field(min_length=1, description="Exact text of the constraint copied from the issue.")
    meaning: str = Field(min_length=1, description="What the constraint means, in English.")


class ModelReference(_ModelPart):
    number: int = Field(ge=1, description="Issue or pull request number from the supplied evidence.")
    reason: str = Field(min_length=1, description="Short evidence-based reason, in English.")


class ModelAnalysis(_ModelPart):
    classification: Classification
    summary: str = Field(min_length=1)
    observed_facts: list[ModelFact]
    constraints: list[ModelConstraint]
    missing_information: list[str]
    suggested_acceptance_criteria: list[str]
    questions: list[str]
    assumptions: list[str]
    # Only analyses made with prompt v1 contain these; v1.1 leaves them to the Evidence Check.
    duplicate_candidates: list[ModelReference] = Field(default_factory=list)
    resolved_candidates: list[ModelReference] = Field(default_factory=list)
    confidence: Confidence
    confidence_note: str
    recommendation: Recommendation
    recommendation_rationale: str

    @field_validator("summary", "confidence_note", "recommendation_rationale", mode="before")
    @classmethod
    def _normalize_text(cls, value: Any) -> Any:
        return _clean_text(value)

    @field_validator("missing_information", "suggested_acceptance_criteria", "questions", "assumptions", mode="before")
    @classmethod
    def _clean_string_lists(cls, value: Any, info) -> Any:
        if not isinstance(value, list):
            return value
        seen: set[str] = set()
        cleaned: list[Any] = []
        for item in value:
            item = _clean_text(item)
            if isinstance(item, str):
                if not item or item.casefold() in seen:
                    continue
                seen.add(item.casefold())
            cleaned.append(item)
        return cleaned[: LIST_LIMITS[info.field_name]]

    @field_validator("observed_facts", "constraints", "duplicate_candidates", "resolved_candidates", mode="before")
    @classmethod
    def _limit_object_lists(cls, value: Any, info) -> Any:
        return value[: LIST_LIMITS[info.field_name]] if isinstance(value, list) else value


def _inline_refs(node: Any, defs: dict[str, Any]) -> Any:
    if isinstance(node, dict):
        if "$ref" in node:
            name = node["$ref"].split("/")[-1]
            return _inline_refs(copy.deepcopy(defs[name]), defs)
        return {key: _inline_refs(value, defs) for key, value in node.items() if key not in {"title", "$defs"}}
    if isinstance(node, list):
        return [_inline_refs(item, defs) for item in node]
    return node


# Fields and values the model is no longer asked for (prompt v1.1): duplicates and resolved work come from
# the Evidence Check. Stored v1 analyses keep them.
EVIDENCE_CHECK_FIELDS = ("duplicate_candidates", "resolved_candidates")


def model_output_schema() -> dict[str, Any]:
    """JSON schema sent to the provider: references inlined, list sizes bounded."""
    schema = ModelAnalysis.model_json_schema()
    resolved = _inline_refs(schema, schema.get("$defs", {}))
    for name in EVIDENCE_CHECK_FIELDS:
        resolved["properties"].pop(name, None)
    resolved["required"] = [name for name in resolved.get("required", []) if name not in EVIDENCE_CHECK_FIELDS]
    for name, limit in LIST_LIMITS.items():
        if name in resolved["properties"]:
            resolved["properties"][name]["maxItems"] = limit
    recommendation = resolved["properties"]["recommendation"]
    recommendation["enum"] = [value for value in recommendation["enum"] if value != "possible_duplicate"]
    return resolved


# ---------------------------------------------------------------- post-processed proposal


class VerifiedQuote(BaseModel):
    text: str
    status: QuoteStatus
    similarity: float = Field(ge=0, le=1)
    original_text: str | None = None  # closest span of the original issue text when not an exact match


class ProposalFact(BaseModel):
    statement: str
    quote: VerifiedQuote


class ProposalConstraint(BaseModel):
    meaning: str
    quote: VerifiedQuote


class CandidateReference(BaseModel):
    number: int
    kind: Literal["issue", "pull_request"]
    url: str
    title: str | None = None
    reason: str


class DiscardedReference(BaseModel):
    field: str
    number: int
    reason: str
    discard_reason: str


class ConstraintConflict(BaseModel):
    """An AI statement removed from the proposal because it contradicts a constraint stated in the issue."""

    field: str
    text: str
    constraint_quote: str
    reason: str


class EvidenceSummary(BaseModel):
    issue_text: bool = True
    other_open_issues: list[int] = Field(default_factory=list)
    pull_requests: list[int] = Field(default_factory=list)
    issue_truncated: bool = False


class AnalysisProposal(BaseModel):
    proposal_id: str
    repository: str
    issue_number: int
    issue_title: str
    issue_url: str
    issue_body_hash: str
    issue_updated_at: datetime
    provider: str
    model: str
    prompt_version: str
    created_at: datetime
    duration_ms: int
    attempts: int

    classification: Classification
    summary: str
    observed_facts: list[ProposalFact]
    constraints: list[ProposalConstraint]
    missing_information: list[str]
    suggested_acceptance_criteria: list[str]
    questions: list[str]
    assumptions: list[str]
    duplicate_candidates: list[CandidateReference]
    resolved_candidates: list[CandidateReference]
    discarded_references: list[DiscardedReference]
    constraint_conflicts: list[ConstraintConflict] = Field(default_factory=list)
    confidence: Confidence
    confidence_note: str
    recommendation: Recommendation
    recommendation_rationale: str
    warnings: list[str] = Field(default_factory=list)
    evidence: EvidenceSummary = Field(default_factory=EvidenceSummary)

    approval_status: ApprovalStatus = "pending"
    analysis_status: AnalysisStatus = "current"
    run_id: int | None = None
    content_hash: str = ""

    HASH_EXCLUDED_FIELDS: ClassVar[set[str]] = {
        "proposal_id", "created_at", "duration_ms", "attempts", "content_hash", "approval_status",
        "analysis_status", "run_id",
    }

    def compute_content_hash(self) -> str:
        payload = self.model_dump(mode="json", exclude=self.HASH_EXCLUDED_FIELDS)
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def with_content_hash(self) -> "AnalysisProposal":
        return self.model_copy(update={"content_hash": self.compute_content_hash()})

    def is_outdated_for(self, current_body_hash: str) -> bool:
        return self.issue_body_hash != current_body_hash

    @property
    def is_current(self) -> bool:
        return self.analysis_status == "current"

    @property
    def classification_label(self) -> str:
        return CLASSIFICATION_LABELS[self.classification]

    @property
    def recommendation_label(self) -> str:
        return RECOMMENDATION_LABELS[self.recommendation]

    @property
    def untraced_fact_count(self) -> int:
        return sum(1 for fact in self.observed_facts if fact.quote.status == "not_found")
