from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.schemas.analysis import (
    EVIDENCE_CHECK_FIELDS,
    LIST_LIMITS,
    AnalysisProposal,
    ModelAnalysis,
    model_output_schema,
)
from tests.conftest import valid_analysis


def _walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def test_output_schema_is_self_contained_and_bounded():
    schema = model_output_schema()
    text = json.dumps(schema)
    assert "$ref" not in text and "$defs" not in text
    assert set(schema["required"]) == set(ModelAnalysis.model_fields) - set(EVIDENCE_CHECK_FIELDS)
    for name, limit in LIST_LIMITS.items():
        if name not in EVIDENCE_CHECK_FIELDS:
            assert schema["properties"][name]["maxItems"] == limit
    assert not set(EVIDENCE_CHECK_FIELDS) & set(schema["properties"])  # v1.1: left to the Evidence Check
    assert "possible_duplicate" not in schema["properties"]["recommendation"]["enum"]
    assert schema["properties"]["observed_facts"]["items"]["required"] == ["statement", "source_quote"]
    assert all("title" not in node for node in _walk(schema))


def test_model_analysis_cleans_dedupes_and_limits_lists():
    data = valid_analysis(
        questions=["  Which   levels? ", "which levels?", "", "Is the tutorial included?"],
        missing_information=[f"Item {i}" for i in range(30)],
        summary="  Multi\n line   summary ",
    )
    analysis = ModelAnalysis.model_validate(data)
    assert analysis.questions == ["Which levels?", "Is the tutorial included?"]
    assert len(analysis.missing_information) == LIST_LIMITS["missing_information"]
    assert analysis.summary == "Multi line summary"


@pytest.mark.parametrize(
    "override",
    [
        {"classification": "epic"},
        {"recommendation": "approve_and_merge"},
        {"confidence": "certain"},
        {"summary": ""},
        {"observed_facts": [{"statement": "x"}]},
        {"duplicate_candidates": [{"number": 0, "reason": "zero"}]},
    ],
    ids=["classification", "recommendation", "confidence", "empty-summary", "fact-without-quote", "invalid-number"],
)
def test_model_analysis_rejects_values_outside_the_contract(override):
    with pytest.raises(ValidationError):
        ModelAnalysis.model_validate(valid_analysis(**override))


def _proposal(**overrides) -> AnalysisProposal:
    base = dict(
        proposal_id="a1", repository="octo/demo", issue_number=84, issue_title="T", issue_url="https://github.com/octo/demo/issues/84",
        issue_body_hash="hash-1", issue_updated_at=datetime(2025, 1, 1, tzinfo=timezone.utc), provider="ollama",
        model="llama3.2:latest", prompt_version="issue-analysis/v1", created_at=datetime.now(timezone.utc),
        duration_ms=1000, attempts=1, classification="feature", summary="S", observed_facts=[], constraints=[],
        missing_information=[], suggested_acceptance_criteria=["AC"], questions=[], assumptions=[],
        duplicate_candidates=[], resolved_candidates=[], discarded_references=[], confidence="low",
        confidence_note="", recommendation="needs_clarification", recommendation_rationale="",
    )
    base.update(overrides)
    return AnalysisProposal(**base).with_content_hash()


def test_content_hash_ignores_run_metadata_but_tracks_content():
    first = _proposal()
    rerun = _proposal(proposal_id="b2", created_at=datetime.now(timezone.utc) + timedelta(hours=1), duration_ms=5, attempts=2)
    changed = _proposal(suggested_acceptance_criteria=["A different criterion"])
    assert len(first.content_hash) == 64
    assert first.content_hash == rerun.content_hash
    assert first.content_hash != changed.content_hash


def test_proposals_are_pending_approval_and_detect_outdated_issues():
    proposal = _proposal()
    assert proposal.approval_status == "pending"
    with pytest.raises(ValidationError):
        _proposal(approval_status="approved")
    assert proposal.is_outdated_for("hash-2")
    assert not proposal.is_outdated_for("hash-1")
    assert proposal.recommendation_label == "Needs clarification"
