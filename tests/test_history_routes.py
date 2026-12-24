"""Slice 3 pages: execution history, analysis history, project management and restart persistence."""

from __future__ import annotations

import re

import pytest

from app import create_app
from app.domain.errors import LLMError
from app.schemas.project import ProjectConfig
from tests.conftest import CSRF_TEST_TOKEN, FakeLLMProvider, analyze, set_csrf, valid_analysis


def text(response) -> str:
    return response.get_data(as_text=True)


def assert_csp_safe(html: str) -> None:
    assert "<script>" not in html
    assert not re.search(r"\sstyle=", html)
    assert not re.search(r"\son[a-z]+=", html)


def services_of(app):
    return app.extensions["factory"]


# ---------------------------------------------------------------- executions


def test_executions_page_starts_empty(client):
    html = text(client.get("/executions/"))
    assert "No executions yet" in html
    assert 'href="/issues/"' in html


def test_successful_run_is_listed_with_details(client):
    analyze(client)
    html = text(client.get("/executions/"))
    assert "1 execution" in html
    assert 'href="/executions/1"' in html
    assert "Succeeded" in html and "Manual" in html
    assert "Replace lateral obstacles with jump obstacles" in html
    assert "fake-model:1b" in html
    assert "Proposal created" in html

    detail = text(client.get("/executions/1"))
    assert "Execution #1" in detail
    for item in ("Succeeded", "Demo Project", "octo/demo", "fake-model:1b", "issue-analysis/v1", "Pending human approval",
                 "View proposal", "https://github.com/octo/demo/issues/84"):
        assert item in detail, item
    proposal_id = services_of(client.application).proposals.latest("demo", 84).proposal_id
    assert f'href="/issues/84/proposals/{proposal_id}"' in detail
    assert "Raw model output" not in detail


def test_failed_run_shows_error_guidance_everywhere(client, fake_llm):
    fake_llm.responses = [LLMError("Could not connect to Ollama at http://127.0.0.1:11434.", code="LLM_UNAVAILABLE")]
    response = analyze(client)
    assert response.headers["Location"].endswith("/issues/84?run=1#analysis")

    issue_html = text(client.get("/issues/84?run=1"))
    assert "queued as execution #1" in issue_html
    assert "Analysis completed in" not in issue_html
    assert "The latest analysis failed" in issue_html
    assert "LLM_UNAVAILABLE" in issue_html
    assert 'href="/executions/1"' in issue_html

    detail = text(client.get("/executions/1"))
    assert "This execution failed" in detail
    assert "Could not connect to Ollama" in detail
    assert "ollama serve" in detail
    assert "LLM_UNAVAILABLE" in detail
    assert "No proposal was created" in detail
    assert text(client.get("/executions/")).count("LLM_UNAVAILABLE") == 1


def test_invalid_output_run_exposes_the_raw_response_escaped(client, fake_llm):
    fake_llm.responses = ['<b>not json</b>']
    analyze(client)
    detail = text(client.get("/executions/1"))
    assert "LLM_INVALID_OUTPUT" in detail
    assert "Raw model output" in detail
    assert "&lt;b&gt;not json&lt;/b&gt;" in detail and "<b>not json</b>" not in detail


def test_failed_banner_disappears_after_a_successful_retry(client, fake_llm):
    fake_llm.responses = [LLMError("Ollama timed out.", code="LLM_TIMEOUT")]
    analyze(client)
    fake_llm.responses = [valid_analysis()]
    analyze(client)
    html = text(client.get("/issues/84"))
    assert "The latest analysis failed" not in html
    assert "Needs clarification" in html


def test_failure_after_success_keeps_showing_the_earlier_proposal(client, fake_llm):
    analyze(client)
    fake_llm.responses = [LLMError("Ollama timed out.", code="LLM_TIMEOUT")]
    analyze(client)
    html = text(client.get("/issues/84"))
    assert "The latest analysis failed" in html
    assert "The analysis below comes from an earlier successful execution." in html
    assert "Traced to the issue" in html


def test_execution_filters(client, fake_llm):
    analyze(client)
    fake_llm.responses = [LLMError("Ollama timed out.", code="LLM_TIMEOUT")]
    analyze(client, number=86)

    failed = text(client.get("/executions/?state=failed"))
    assert 'href="/executions/2"' in failed and 'href="/executions/1"' not in failed
    succeeded = text(client.get("/executions/?state=succeeded"))
    assert 'href="/executions/1"' in succeeded and 'href="/executions/2"' not in succeeded
    other_project = text(client.get("/executions/?project=second"))
    assert "No matching executions" in other_project
    unknown = text(client.get("/executions/?state=bogus&project=nope"))
    assert "2 executions" in unknown


def test_unknown_execution_is_not_found(client):
    response = client.get("/executions/999")
    assert response.status_code == 404
    assert "Page not found" in text(response)


def test_duplicate_run_is_rejected_with_a_clear_message(client, fake_llm):
    project = services_of(client.application).projects.get("demo")
    services_of(client.application).execution.create_run(project, 84)
    response = analyze(client)
    assert response.headers["Location"].endswith("/issues/84#analysis")
    html = text(client.get("/issues/84"))
    assert "Issue #84 already has an analysis in progress (execution #1)." in html
    assert "Analysis in progress" in html
    assert 'action="/issues/84/analyze"' not in html
    assert fake_llm.calls == []
    assert services_of(client.application).runs.count() == 1


def test_execution_of_another_project_offers_to_switch(client):
    analyze(client)
    set_csrf(client)
    client.post("/projects/activate", data={"csrf_token": CSRF_TEST_TOKEN, "slug": "second"})
    detail = text(client.get("/executions/1"))
    assert "switches to Demo Project" in detail
    assert 'name="next" value="/issues/84/proposals/' in detail


# ---------------------------------------------------------------- analysis history


def test_reanalysis_keeps_history_and_superseded_versions(client):
    analyze(client)
    first_id = services_of(client.application).proposals.latest("demo", 84).proposal_id
    analyze(client)
    current_id = services_of(client.application).proposals.latest("demo", 84).proposal_id
    assert current_id != first_id

    html = text(client.get("/issues/84"))
    assert "Analysis history" in html
    assert "2 stored analyses" in html
    assert "Superseded" in html
    assert f'href="/issues/84/proposals/{first_id}#analysis"' in html
    assert 'href="/executions/2"' in html

    old = text(client.get(f"/issues/84/proposals/{first_id}"))
    assert "Earlier analysis." in old
    assert "View the current analysis" in old
    assert "Execution #1" in old
    assert "Not approved" in old


def test_proposal_urls_are_validated(client):
    analyze(client)
    proposal_id = services_of(client.application).proposals.latest("demo", 84).proposal_id
    assert client.get(f"/issues/86/proposals/{proposal_id}").status_code == 404
    assert client.get("/issues/84/proposals/does-not-exist").status_code == 404


def test_issue_list_shows_when_the_issue_was_analyzed(client):
    analyze(client)
    assert "Analyzed just now" in text(client.get("/issues/"))


# ---------------------------------------------------------------- restart persistence


def test_projects_proposals_and_runs_survive_a_restart(settings, fake_github):
    first = create_app(settings, github_reader=fake_github, llm_provider=FakeLLMProvider())
    client = first.test_client()
    analyze(client)
    token = set_csrf(client)
    client.post("/projects/new", data={"csrf_token": token, "name": "Billing API", "repository": "acme/billing",
                                       "dev_branch": "dev", "stable_branch": "main", "stack": "dotnet",
                                       "max_batch_size": "4"})
    proposal_id = services_of(first).proposals.latest("demo", 84).proposal_id
    project = services_of(first).projects.get("demo")
    services_of(first).execution.create_run(project, 86)  # left queued when the Factory stops
    services_of(first).close()

    second = create_app(settings, github_reader=fake_github, llm_provider=FakeLLMProvider())
    try:
        client = second.test_client()
        html = text(client.get("/issues/84"))
        assert "Traced to the issue" in html
        assert proposal_id in html
        assert "Billing API" in text(client.get("/projects/"))
        runs = text(client.get("/executions/"))
        assert "2 executions" in runs
        assert "INTERRUPTED_BY_RESTART" in runs
        assert "This execution was interrupted" in text(client.get("/executions/2"))
        assert "The latest analysis was interrupted" in text(client.get("/issues/86"))
    finally:
        services_of(second).close()


def test_seed_file_is_only_used_for_an_empty_database(settings, fake_github, projects_file):
    first = create_app(settings, github_reader=fake_github, llm_provider=FakeLLMProvider())
    services_of(first).projects.update("demo", ProjectConfig(**{**services_of(first).projects.get("demo").model_dump(),
                                                                "name": "Renamed Demo"}))
    services_of(first).close()
    projects_file.write_text('{"projects": []}', encoding="utf-8")
    second = create_app(settings, github_reader=fake_github, llm_provider=FakeLLMProvider())
    try:
        assert [p.name for p in services_of(second).projects.list()] == ["Renamed Demo", "Second Project"]
    finally:
        services_of(second).close()


# ---------------------------------------------------------------- project management


def project_form(**overrides):
    data = {"csrf_token": CSRF_TEST_TOKEN, "name": "Billing API", "slug": "", "repository": "acme/billing",
            "dev_branch": "dev", "stable_branch": "main", "stack": "dotnet", "description": "Invoices.",
            "github_project_url": "", "max_batch_size": "4"}
    data.update(overrides)
    return data


def test_new_project_form_renders(client):
    html = text(client.get("/projects/new"))
    assert "Add project" in html
    for label in ("Project name", "GitHub repository", "Development branch", "Stable branch", "Maximum batch size"):
        assert label in html
    assert 'value="5"' in html


def test_create_project_requires_csrf(client):
    response = client.post("/projects/new", data={**project_form(), "csrf_token": "wrong"})
    assert response.status_code == 400
    assert services_of(client.application).projects.get("billing-api") is None


def test_create_project_generates_slug_and_lists_it(client):
    set_csrf(client)
    response = client.post("/projects/new", data=project_form())
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/projects/")
    project = services_of(client.application).projects.get("billing-api")
    assert (project.repository, project.stack, project.max_batch_size) == ("acme/billing", "dotnet", 4)
    html = text(client.get("/projects/"))
    assert "Project Billing API was added." in html
    assert "acme/billing" in html
    assert 'href="/projects/billing-api/edit"' in html


@pytest.mark.parametrize(
    ("overrides", "field_message"),
    [
        ({"repository": "not a repo"}, "owner/repository"),
        ({"repository": "OCTO/demo"}, "already registered as the project Demo Project"),
        ({"slug": "demo", "repository": "acme/new"}, "Another project already uses this slug."),
        ({"name": ""}, "Enter a project name"),
        ({"max_batch_size": "50"}, "Enter a whole number between 1 and 20."),
        ({"github_project_url": "https://evil.example.com/x"}, "github.com"),
    ],
)
def test_create_project_shows_field_errors_and_keeps_values(client, overrides, field_message):
    set_csrf(client)
    response = client.post("/projects/new", data=project_form(**overrides))
    assert response.status_code == 400
    html = text(response)
    assert "The project was not saved" in html
    assert field_message in html
    assert 'aria-invalid="true"' in html
    assert 'value="dotnet"' in html  # other values are preserved
    assert services_of(client.application).projects.count() == 2


def test_edit_project_updates_fields_but_not_the_slug(client):
    html = text(client.get("/projects/second/edit"))
    assert "Edit Second Project" in html
    assert 'value="octo/second"' in html
    assert "cannot be changed" in html

    set_csrf(client)
    response = client.post("/projects/second/edit", data=project_form(slug="hijack", name="Second Renamed",
                                                                       repository="octo/second"))
    assert response.status_code == 302
    project = services_of(client.application).projects.get("second")
    assert project.name == "Second Renamed"
    assert services_of(client.application).projects.get("hijack") is None
    assert "Project Second Renamed was updated." in text(client.get("/projects/"))


def test_edit_project_rejects_a_repository_used_elsewhere(client):
    set_csrf(client)
    response = client.post("/projects/second/edit", data=project_form(repository="octo/demo"))
    assert response.status_code == 400
    assert "already registered as the project Demo Project" in text(response)


def test_edit_unknown_project_is_not_found(client):
    assert client.get("/projects/nope/edit").status_code == 404


def test_empty_registry_links_to_the_project_form(settings, fake_github, projects_file):
    projects_file.write_text('{"projects": []}', encoding="utf-8")
    app = create_app(settings, github_reader=fake_github, llm_provider=FakeLLMProvider())
    try:
        client = app.test_client()
        for path in ("/", "/issues/", "/projects/", "/issues/84"):
            html = text(client.get(path))
            assert "No projects configured" in html, path
            assert 'href="/projects/new"' in html, path
            assert "projects.json" not in html, path
    finally:
        services_of(app).close()


def test_settings_shows_the_database_location(client):
    html = text(client.get("/settings/"))
    assert "factory.db" in html


@pytest.mark.parametrize("path", ["/executions/", "/executions/1", "/projects/new", "/projects/demo/edit", "/issues/84"])
def test_new_pages_keep_csp_rules(client, path):
    analyze(client)
    response = client.get(path)
    assert response.status_code == 200
    assert_csp_safe(text(response))
