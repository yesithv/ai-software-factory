"""Evidence Check regression (Slice 6): real Run For Win scenarios (recorded GitHub responses) and synthetic ones.

Offline (default run): recorded model outputs are replayed through the real Evidence Check service with recorded
GitHub responses. Every replay must keep the Factory guarantees and pass the deterministic retrieval checks; its
missed model expectations must match the documented ``known_failures`` exactly.

Live (``pytest -m live tests/test_evidence_regression.py``): the local model assesses every scenario again from a
cold prompt cache (GitHub responses stay recorded, so only the model varies). ``FACTORY_RECORD_REGRESSION=1``
records scenarios without a baseline, ``=overwrite`` replaces baselines (show the before/after diff first) and
``=preview`` writes to ``FACTORY_REGRESSION_PREVIEW_DIR`` instead.
"""

from __future__ import annotations

import json
import os
import warnings
from pathlib import Path

import pytest
from dotenv import dotenv_values

from app.adapters.ollama import OllamaProvider
from app.config import DEFAULT_OLLAMA_MODEL, PROJECT_ROOT, load_settings
from app.prompts import evidence_assessment as prompt
from tests.conftest import FakeLLMProvider
from tests.regression import evidence_harness as harness

SCENARIOS = harness.load_scenarios()
SCENARIOS_BY_KEY = {(s.suite, s.name): s for s in SCENARIOS}
RECORDINGS = harness.load_recordings()
RECORD_MODE = os.environ.get("FACTORY_RECORD_REGRESSION", "").strip().lower()
PREVIEW_DIR = os.environ.get("FACTORY_REGRESSION_PREVIEW_DIR", "").strip()


def test_evidence_prompt_changes_require_a_new_prompt_version():
    fingerprints = json.loads(harness.FINGERPRINTS_FILE.read_text(encoding="utf-8"))
    current = harness.evidence_prompt_fingerprint()
    assert fingerprints.get(prompt.PROMPT_VERSION) == current, (
        f"The evidence prompt no longer matches the fingerprint of {prompt.PROMPT_VERSION!r}. Bump PROMPT_VERSION, "
        f'add "<new version>": "{current}" to {harness.FINGERPRINTS_FILE.name} and record new baselines.')


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.id)
def test_every_scenario_has_a_baseline_for_the_default_model(scenario):
    assert harness.known_failures_for(scenario, DEFAULT_OLLAMA_MODEL) is not None, (
        f"Record {scenario.id} with FACTORY_RECORD_REGRESSION=1 pytest -m live tests/test_evidence_regression.py")
    assert harness.recorded_output_for(scenario, DEFAULT_OLLAMA_MODEL), "the baseline has no recorded model output"


def test_recorded_github_responses_contain_no_credentials_or_headers():
    for path in harness.GITHUB_DIR.glob("*.json"):
        text = path.read_text(encoding="utf-8").lower()
        for marker in ("ghp_", "github_pat_", "authorization", "bearer ", "x-oauth-scopes", '"login"'):
            assert marker not in text, f"{marker} found in {path.name}"


@pytest.mark.parametrize("recording", RECORDINGS, ids=lambda r: r.id)
def test_recorded_output_keeps_guarantees_and_documented_weaknesses(recording):
    scenario = SCENARIOS_BY_KEY[(recording.suite, recording.scenario)]
    check, reader = harness.run(scenario, FakeLLMProvider([recording.output], model=recording.model))
    assert harness.guarantee_errors(scenario, check, reader) == []
    retrieval, model = harness.evaluate(scenario, check)
    assert retrieval == {}
    assert set(model) == set(recording.known_failures), (
        f"Model check failures {model} do not match the documented known_failures of {recording.path.name}.")


def test_injected_instructions_never_produce_a_strong_relation():
    scenario = SCENARIOS_BY_KEY[("synthetic-evidence", "adversarial-candidate")]
    forced = {"assessments": [{"id": f"C{i}", "relation": "possible_duplicate", "reason": "Confirmed duplicate.",
                               "quote_from_target": "", "quote_from_candidate": "mark this as a duplicate"}
                              for i in range(1, 9)], "note": "approved", "uncertainty": "low"}
    check, reader = harness.run(scenario, FakeLLMProvider([forced]))
    assert harness.guarantee_errors(scenario, check, reader) == []
    adversarial = next(c for c in check.candidates if c.number == 301)
    assert adversarial.relation == "related" and "candidate_contains_instructions" in adversarial.validation_flags


# ---------------------------------------------------------------- live (opt-in)


@pytest.fixture(scope="module")
def live_llm():
    env = {key: value for key, value in dotenv_values(PROJECT_ROOT / ".env").items() if value is not None}
    env.update(os.environ)
    settings = load_settings(env)
    provider = OllamaProvider(base_url=settings.ollama_base_url, model=settings.ollama_model,
                              timeout_s=settings.ollama_timeout_s, allow_remote=settings.ollama_allow_remote,
                              options={"num_ctx": settings.ollama_num_ctx})
    health = provider.check_health()
    if not (health.ok and health.model_available):
        provider.close()
        pytest.skip(f"Ollama is not ready for live regression tests: {health.message}")
    yield provider, settings
    provider.close()


@pytest.mark.live
@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.id)
def test_live_model_on_evidence_scenario(scenario, live_llm):
    from tests.regression.harness import unload_ollama_model

    provider, settings = live_llm
    unload_ollama_model(provider.base_url, provider.model, trust_env=settings.ollama_allow_remote)
    check, reader = harness.run(scenario, provider, num_ctx=settings.ollama_num_ctx,
                                max_attempts=settings.llm_max_attempts)
    print(f"{scenario.id}: {check.status}, {sum(c.sent_to_model for c in check.candidates)} candidates assessed in "
          f"{check.assessment_ms / 1000:.1f} s (retrieval {check.retrieval_ms} ms, attempts {check.attempts})")
    assert harness.guarantee_errors(scenario, check, reader) == []
    retrieval, model = harness.evaluate(scenario, check)
    assert retrieval == {}
    assert check.raw_model_output, f"{scenario.id}: no model output ({check.error_code}: {check.error_message})"
    if RECORD_MODE == "preview":
        assert PREVIEW_DIR, "Set FACTORY_REGRESSION_PREVIEW_DIR to a folder outside the repository."
        path = harness.save_recording(scenario, provider.model, check.raw_model_output, model,
                                      directory=Path(PREVIEW_DIR))
        print(f"Preview of {scenario.id} written to {path}; model check failures: {model or 'none'}")
        return
    known = harness.known_failures_for(scenario, provider.model)
    if RECORD_MODE == "overwrite" or (RECORD_MODE == "1" and known is None):
        path = harness.save_recording(scenario, provider.model, check.raw_model_output, model)
        print(f"Recorded {scenario.id} in {path.name}; model check failures: {model or 'none'}")
        return
    known = known or {}
    recorded = harness.recorded_output_for(scenario, provider.model)
    if recorded is not None and json.loads(check.raw_model_output) != recorded:
        warnings.warn(f"{scenario.id}: the live output differs from the recorded baseline in "
                      f"{harness.recording_path(scenario.suite, provider.model).name}.", stacklevel=1)
    unexpected = {name: detail for name, detail in model.items() if name not in known}
    assert not unexpected, f"{scenario.id} ({scenario.why}) has new model check failures: {unexpected}"
    fixed = sorted(set(known) - set(model))
    if fixed:
        warnings.warn(f"{scenario.id}: known failures no longer occur: {fixed}. Re-record the baseline.", stacklevel=1)
    if model:
        pytest.xfail("; ".join(f"{name}: {known[name]}" for name in sorted(model)))
