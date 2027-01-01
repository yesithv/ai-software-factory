from __future__ import annotations

import re

from app.domain.errors import LLMError
from app.ports.llm import LLMHealth
from tests.conftest import analyze, make_issue, set_csrf, valid_analysis


def test_issue_without_analysis_offers_to_run_one(client):
    html = client.get("/issues/84").get_data(as_text=True)
    assert "No analysis yet" in html
    assert 'action="/issues/84/analyze"' in html
    assert "fake-model:1b" in html
    assert "Nothing is written to GitHub." in html


def test_analyze_requires_csrf_token(client, fake_llm):
    response = client.post("/issues/84/analyze")
    assert response.status_code == 400
    assert fake_llm.calls == []


def test_analyze_shows_structured_proposal_separated_from_the_issue(client, fake_github):
    response = analyze(client)
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/issues/84?run=1#analysis")

    html = client.get("/issues/84?run=1").get_data(as_text=True)
    assert "Analysis of issue #84 queued as execution #1." in html
    assert "Analysis completed in" in html
    assert "Confirmed source: GitHub" in html
    for text in ("AI-generated", "Proposed", "Not approved", "Pending approval", "Approvals and scope decisions happen in GitHub",
                 "Traced to the issue", "AI suggestions", "Proposals — not confirmed", "Assumptions and uncertainty",
                 "Related work", "Provenance and traceability", "Analyze again"):
        assert text in html, text
    assert "The total number of obstacles must not increase." in html
    assert "Exact quote" in html
    assert "The number of obstacles per race does not increase." in html
    assert "Should the tutorial also change?" in html
    assert "issue-analysis/v1" in html
    assert all(call[0] in fake_github.READ_CALLS for call in fake_github.calls)
    assert {"search", "timeline"} <= {call[0] for call in fake_github.calls}  # the Evidence Check ran


def test_analysis_page_keeps_csp_rules(client):
    analyze(client)
    html = client.get("/issues/84").get_data(as_text=True)
    assert "<script>" not in html
    assert not re.search(r"\sstyle=", html)
    assert not re.search(r"\son[a-z]+=", html)


def test_ai_output_is_escaped(client, fake_llm):
    fake_llm.responses = [valid_analysis(summary='<img src=x onerror="alert(1)">', questions=["<script>alert(2)</script>"])]
    analyze(client)
    html = client.get("/issues/84").get_data(as_text=True)
    assert "<img src=x" not in html and "<script>alert(2)" not in html
    assert "&lt;img src=x" in html


def test_approximate_quotes_show_the_original_issue_text(client, fake_github, fake_llm):
    fake_github.issues[0] = make_issue(84, "Obstacles", "pero ojo, no agregar más cantidad de obtáculos sino cambiarlos")
    fake_llm.responses = [valid_analysis(
        observed_facts=[],
        constraints=[{"quote": "no agregar más cantidad de obst¬culos", "meaning": "Do not add more obstacles."}],
    )]
    analyze(client)
    html = client.get("/issues/84").get_data(as_text=True)
    assert "Approximate quote" in html
    assert "<p>no agregar más cantidad de obtáculos</p>" in html
    assert "The model's copy differed: <q>no agregar más cantidad de obst¬culos</q>" in html


def test_failed_analysis_shows_guidance_and_stores_nothing(client, fake_llm):
    fake_llm.responses = [LLMError("Could not connect to Ollama at http://127.0.0.1:11434.", code="LLM_UNAVAILABLE")]
    response = analyze(client)
    assert response.status_code == 302
    html = client.get("/issues/84").get_data(as_text=True)
    assert "The latest analysis failed" in html
    assert "Could not connect to Ollama" in html
    assert "ollama serve" in html
    assert "LLM_UNAVAILABLE" in html
    assert "No analysis yet" in html


def test_invalid_model_output_reports_error_code(client, fake_llm):
    fake_llm.responses = ["not json"]
    analyze(client)
    html = client.get("/issues/84").get_data(as_text=True)
    assert "LLM_INVALID_OUTPUT" in html
    assert "No analysis yet" in html


def test_analysis_becomes_outdated_when_the_issue_changes(client, fake_github):
    analyze(client)
    assert "Outdated." not in client.get("/issues/84").get_data(as_text=True)
    fake_github.issues[0] = make_issue(84, "Replace lateral obstacles with jump obstacles", "New scope: add more obstacles.")
    html = client.get("/issues/84").get_data(as_text=True)
    assert "Outdated." in html
    assert "Run the analysis again" in html
    list_html = client.get("/issues/").get_data(as_text=True)
    assert "Outdated" in list_html


def test_issue_list_shows_analysis_status(client):
    html = client.get("/issues/").get_data(as_text=True)
    assert html.count("Not analyzed") == 3
    analyze(client)
    html = client.get("/issues/").get_data(as_text=True)
    assert html.count("Not analyzed") == 2
    assert "Needs clarification" in html


def test_analyses_are_kept_per_project(client):
    analyze(client)
    client.post("/projects/activate", data={"csrf_token": "test-csrf-token", "slug": "second"})
    html = client.get("/issues/5").get_data(as_text=True)
    assert "No analysis yet" in html


def test_analyzing_unknown_issue_records_a_not_found_run(client, fake_llm):
    analyze(client, number=404)
    html = client.get("/executions/1").get_data(as_text=True)
    assert "GITHUB_NOT_FOUND" in html
    assert "This execution failed" in html
    assert fake_llm.calls == []


def test_settings_tests_ollama_connection(client, fake_llm):
    token = set_csrf(client)
    response = client.post("/settings/test-ollama", data={"csrf_token": token}, follow_redirects=True)
    assert "Connected (fake) with fake-model:1b." in response.get_data(as_text=True)
    assert fake_llm.health_checks == 2  # the test itself, and the list of installed models on the page


def test_settings_reports_missing_model_with_guidance(client, fake_llm):
    fake_llm.health = LLMHealth(ok=False, provider="fake-llm", base_url="http://127.0.0.1:11434", model="fake-model:1b",
                                error_code="LLM_MODEL_NOT_FOUND", available_models=["qwen2.5:7b"],
                                message="Ollama is running, but the model fake-model:1b is not installed.")
    token = set_csrf(client)
    html = client.post("/settings/test-ollama", data={"csrf_token": token}, follow_redirects=True).get_data(as_text=True)
    assert "is not installed" in html
    assert "ollama pull" in html
    assert "Installed models: qwen2.5:7b." in html


def test_dashboard_shows_ollama_status(client, fake_llm):
    html = client.get("/").get_data(as_text=True)
    assert "Connected (fake-model:1b)" in html
    client.get("/")
    assert fake_llm.health_checks == 1  # cached between page loads


def test_dashboard_survives_a_failing_health_check(client, fake_llm):
    def broken():
        raise RuntimeError("boom")

    fake_llm.check_health = broken
    response = client.get("/")
    assert response.status_code == 200
    assert "The model check failed (RuntimeError)." in response.get_data(as_text=True)


def test_constraint_conflicts_are_shown_apart_from_the_proposal(client, fake_llm):
    fake_llm.responses = [valid_analysis(assumptions=["Obstacles are added in addition to the existing obstacles."])]
    analyze(client)
    html = client.get("/issues/84").get_data(as_text=True)
    assert "Conflicts with issue constraints" in html
    assert "Set aside by the Factory" in html
    assert "<s>Obstacles are added in addition to the existing obstacles.</s>" in html
    assert "The model did not report assumptions." in html
