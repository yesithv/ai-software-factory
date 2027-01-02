"""The comparison of another model with the recorded llama3.2 outputs, offline with scripted answers."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import DEFAULT_OLLAMA_MODEL, PROJECT_ROOT
from app.domain.errors import InvalidModelOutput, LLMError
from tests.conftest import FakeLLMProvider
from tests.regression import compare_model, evidence_harness, harness


def baselines() -> dict[Path, bytes]:
    return {path: path.read_bytes() for folder in (harness.RECORDINGS_DIR, evidence_harness.RECORDINGS_DIR)
            for path in folder.glob("*.json")}


def recorded_answers() -> list[dict]:
    """The recorded llama3.2 answers in the order in which the comparison asks for them."""
    analysis = {(r.suite, r.number): r.output for r in harness.load_recordings("issue-analysis/v1.1")}
    return [*(analysis[s.suite, s.issue.number] for s in harness.all_scenarios()),
            *(evidence_harness.recorded_output_for(s, DEFAULT_OLLAMA_MODEL) for s in evidence_harness.load_scenarios())]


def test_the_recorded_answers_compare_equal_and_no_baseline_changes(tmp_path, capsys):
    before = baselines()
    assert compare_model.main(["--output", str(tmp_path)], llm=FakeLLMProvider(recorded_answers())) == 0
    assert baselines() == before
    report = next(tmp_path.glob("*/report.md")).read_text(encoding="utf-8")
    total = len(harness.all_scenarios()) + len(evidence_harness.load_scenarios())
    assert f"Scenarios answered: {total} of {total} tried" in report
    assert "New miss" not in report and "Fixed `" not in report and "guarantees broken: 0" in report
    assert len(list(tmp_path.glob("*/*.json"))) == total
    assert "The baselines were not changed." in capsys.readouterr().out


def test_new_and_fixed_misses_are_listed(tmp_path):
    """The recorded answer for #76 is a wrong answer for #84, without the number that llama3.2 invented there."""
    recordings = harness.load_recordings("issue-analysis/v1.1")
    output = next(r.output for r in recordings if (r.suite, r.number) == ("run-for-win", 76))
    compare_model.main(["--only", "analysis run-for-win-84", "--output", str(tmp_path)], llm=FakeLLMProvider([output]))
    report = next(tmp_path.glob("*/report.md")).read_text(encoding="utf-8")
    assert "New miss `quotes_traceable`" in report and "Fixed `no_invented_numbers`" in report


@pytest.mark.parametrize("error,tried", [(LLMError("Not signed in."), 1), (InvalidModelOutput("Bad JSON."), 8)],
                         ids=["unavailable-stops", "one-bad-answer-continues"])
def test_errors_are_reported_and_only_an_unavailable_model_stops_the_rest(tmp_path, error, tried):
    assert compare_model.main(["--only", "analysis", "--output", str(tmp_path)], llm=FakeLLMProvider([error])) == 1
    report = next(tmp_path.glob("*/report.md")).read_text(encoding="utf-8")
    assert f"Scenarios answered: 0 of {tried} tried" in report and "no answer" in report


def test_results_are_never_written_inside_the_repository():
    with pytest.raises(SystemExit, match="outside the repository"):
        compare_model.main(["--output", str(PROJECT_ROOT / "tests" / "regression")], llm=FakeLLMProvider())


def test_sonnet_is_asked_through_claude_code_without_tools():
    provider = compare_model.cli_provider("claude", "sonnet")
    assert (provider.provider_name, provider.model) == ("claude-code", "sonnet")
