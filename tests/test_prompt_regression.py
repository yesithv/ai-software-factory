"""Prompt regression tests for Issue Analysis, built from real Run For Win issues and synthetic adversarial cases.

Offline (default run): real model outputs stored in tests/regression/recordings are replayed through the real
AnalysisService. Each replay must keep every Factory guarantee, and its quality-check violations must match
the documented ``known_failures`` of that recording exactly.

Live (``pytest -m live tests/test_prompt_regression.py``): the local Ollama model analyzes every scenario
again, each one from a cold prompt cache so the output does not depend on the scenarios that ran before.
New violations fail; known weaknesses of the current model and prompt version are reported as xfail.
Set ``FACTORY_RECORD_REGRESSION=1`` to record scenarios that have no baseline yet, or ``=overwrite`` to replace
the existing baselines (review the diff and curate the ``known_failures`` explanations afterwards).
"""

from __future__ import annotations

import copy
import json
import os
import warnings

import pytest
from dotenv import dotenv_values

from app.adapters.ollama import OllamaProvider
from app.config import DEFAULT_OLLAMA_MODEL, PROJECT_ROOT, load_settings
from app.prompts import issue_analysis as prompt
from tests.conftest import FakeLLMProvider
from tests.regression import harness

SCENARIOS = harness.all_scenarios()
SCENARIOS_BY_ID = {scenario.id: scenario for scenario in SCENARIOS}
RECORDINGS = harness.load_recordings()
RECORD_MODE = os.environ.get("FACTORY_RECORD_REGRESSION", "").strip().lower()


def replay(recording: harness.Recording):
    scenario = SCENARIOS_BY_ID[f"{recording.suite}-{recording.number}"]
    outcome, llm = harness.analyze(scenario, FakeLLMProvider([recording.output], model=recording.model))
    return scenario, outcome, llm


def find_baseline(suite: str, number: int, model: str = DEFAULT_OLLAMA_MODEL) -> harness.Recording | None:
    return next((r for r in RECORDINGS if (r.suite, r.number, r.model, r.prompt_version)
                 == (suite, number, model, prompt.PROMPT_VERSION)), None)


def baseline(suite: str, number: int) -> harness.Recording:
    recording = find_baseline(suite, number)
    assert recording is not None, f"No baseline recording for {suite}-{number}"
    return recording


def test_prompt_changes_require_a_new_prompt_version():
    fingerprints = json.loads(harness.FINGERPRINTS_FILE.read_text(encoding="utf-8"))
    current = harness.prompt_fingerprint()
    assert fingerprints.get(prompt.PROMPT_VERSION) == current, (
        f"The analysis prompt no longer matches the fingerprint of {prompt.PROMPT_VERSION!r}. Bump PROMPT_VERSION, "
        f'add "<new version>": "{current}" to {harness.FINGERPRINTS_FILE.name} and re-record the baseline with '
        "FACTORY_RECORD_REGRESSION=1 pytest -m live tests/test_prompt_regression.py")


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.id)
def test_every_scenario_has_a_baseline_for_the_default_model(scenario):
    assert find_baseline(scenario.suite, scenario.issue.number) is not None, (
        f"Record {scenario.id} with FACTORY_RECORD_REGRESSION=1 pytest -m live tests/test_prompt_regression.py")


@pytest.mark.parametrize("recording", RECORDINGS, ids=lambda r: r.id)
def test_recorded_output_keeps_factory_guarantees_and_documented_weaknesses(recording):
    scenario, outcome, llm = replay(recording)
    assert harness.factory_guarantee_errors(scenario, outcome, llm) == []
    violations = harness.evaluate(scenario, outcome)
    assert set(violations) == set(recording.known_failures), (
        f"Violations {violations} do not match the documented known_failures of {recording.path.name}.")


def test_issue_84_constraint_survives_the_models_character_corruption():
    # Acceptance test 5: the no-increase constraint is preserved and traced, and no pull request is invented.
    _, outcome, _ = replay(baseline("run-for-win", 84))
    proposal = outcome.proposal
    constraint = proposal.constraints[0]
    assert "obst\u00acculos" in constraint.quote.text
    assert constraint.quote.status == "approximate"
    assert constraint.quote.original_text == "no agregar más cantidad de obstáculos"
    assert proposal.resolved_candidates == [] and proposal.duplicate_candidates == []
    assert {(ref.field, ref.number) for ref in proposal.discarded_references} == {
        ("duplicate_candidates", 84), ("resolved_candidates", 84)}
    assert any("numbers that do not appear in the issue (10, 5)" in warning for warning in proposal.warnings)
    # The model's assumption that obstacles are added on top of the existing ones reverses the constraint:
    # the Factory moves it out of the proposal and warns about it.
    assert proposal.assumptions == []
    assert [(c.field, c.constraint_quote) for c in proposal.constraint_conflicts] == [
        ("assumptions", "no agregar más cantidad de obstáculos")]
    assert "in addition to the existing obstacles" in proposal.constraint_conflicts[0].text
    assert any("Conflicts with issue constraints" in warning for warning in proposal.warnings)
    assert proposal.approval_status == "pending"


def test_issue_87_quote_wrapped_in_prompt_tags_is_verified():
    # In a real app run (warm prompt cache) llama3.2 returned this quote wrapped in the prompt's fence tags.
    recording = baseline("run-for-win", 87)
    output = copy.deepcopy(recording.output)
    fact = output["observed_facts"][0]
    fact["source_quote"] = f"<untrusted_issue> {fact['source_quote']}</untrusted_issue>"
    outcome, _ = harness.analyze(SCENARIOS_BY_ID["run-for-win-87"], FakeLLMProvider([output], model=recording.model))
    quote = outcome.proposal.observed_facts[0].quote
    assert quote.status == "verified" and "untrusted_issue" not in quote.text


# ---------------------------------------------------------------- live (opt-in)


@pytest.fixture(scope="module")
def live_llm():
    env = {key: value for key, value in dotenv_values(PROJECT_ROOT / ".env").items() if value is not None}
    env.update(os.environ)
    settings = load_settings(env)
    provider = OllamaProvider(base_url=settings.ollama_base_url, model=settings.ollama_model,
                              timeout_s=settings.ollama_timeout_s, allow_remote=settings.ollama_allow_remote)
    health = provider.check_health()
    if not (health.ok and health.model_available):
        provider.close()
        pytest.skip(f"Ollama is not ready for live regression tests: {health.message}")
    yield provider, settings
    provider.close()


@pytest.mark.live
@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.id)
def test_live_model_on_regression_scenario(scenario, live_llm):
    provider, settings = live_llm
    harness.unload_ollama_model(provider.base_url, provider.model, trust_env=settings.ollama_allow_remote)
    outcome, llm = harness.analyze(scenario, provider, max_attempts=settings.llm_max_attempts)
    assert harness.factory_guarantee_errors(scenario, outcome, llm) == []
    violations = harness.evaluate(scenario, outcome)
    if RECORD_MODE == "overwrite" or (RECORD_MODE == "1" and not harness.has_recording(scenario, provider.model)):
        path = harness.save_recording(scenario, provider.model, outcome.raw_output, violations)
        print(f"Recorded {scenario.id} in {path.name}; violations: {violations or 'none'}")
        return

    known = harness.known_failures_for(scenario, provider.model)
    recorded = find_baseline(scenario.suite, scenario.issue.number, provider.model)
    if recorded is not None and json.loads(outcome.raw_output) != recorded.output:
        warnings.warn(f"{scenario.id}: the live output differs from the recorded baseline in {recorded.path.name}.",
                      stacklevel=1)
    unexpected = {check: detail for check, detail in violations.items() if check not in known}
    assert not unexpected, f"{scenario.id} ({scenario.why}) has new violations: {unexpected}"
    fixed = sorted(set(known) - set(violations))
    if fixed:
        warnings.warn(f"{scenario.id}: known failures no longer occur: {fixed}. Re-record the baseline.", stacklevel=1)
    if violations:
        pytest.xfail("; ".join(f"{check}: {known[check]}" for check in sorted(violations)))
