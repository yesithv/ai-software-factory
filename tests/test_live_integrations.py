"""Opt-in checks against the real GitHub REST API and the local Ollama (``pytest -m live``).

They use the application's .env configuration and only read: the first registered project's open issues are
listed and one is fetched again, the Evidence Check searches GitHub and reads one timeline, the Approval Gate
reads one Issue's comments, and Ollama answers one tiny structured-output request.
"""

from __future__ import annotations

import json
import os

import pytest
from dotenv import dotenv_values

from app.adapters.github_rest import GitHubRestReader
from app.adapters.ollama import OllamaProvider
from app.adapters.tls import build_ssl_context
from app.config import PROJECT_ROOT, load_settings
from app.ports.llm import ChatMessage
from app.services.project_service import load_projects_file

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def settings():
    env = {key: value for key, value in dotenv_values(PROJECT_ROOT / ".env").items() if value is not None}
    env.update(os.environ)
    return load_settings(env)


@pytest.fixture(scope="module")
def github(settings):
    reader = GitHubRestReader(token=settings.github_token, api_url=settings.github_api_url,
                              timeout_s=settings.github_timeout_s, verify=build_ssl_context(settings.ca_bundle))
    yield reader
    reader.close()


def test_github_returns_the_real_open_issues_of_the_first_project(settings, github):
    repository = load_projects_file(settings.projects_file)[0].repository
    status = github.check_status(repository)
    assert status.ok, f"GitHub ({status.auth_mode}): {status.message}"

    listing = github.list_open_issues(repository, force_refresh=True)
    assert all(issue.state == "open" and "/pull/" not in issue.url for issue in listing.issues)
    updated = [issue.updated_at for issue in listing.issues]
    assert updated == sorted(updated, reverse=True)
    if listing.issues:
        first = listing.issues[0]
        fetched = github.get_issue(repository, first.number)
        assert (fetched.number, fetched.title, fetched.body) == (first.number, first.title, first.body)


def test_ollama_serves_the_configured_model_with_structured_output(settings):
    provider = OllamaProvider(base_url=settings.ollama_base_url, model=settings.ollama_model,
                              timeout_s=settings.ollama_timeout_s, allow_remote=settings.ollama_allow_remote)
    try:
        health = provider.check_health()
        assert health.ok and health.model_available, health.message
        schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}
        response = provider.complete_json([ChatMessage("user", 'Reply with the JSON object {"answer": "ok"}.')], schema)
        assert isinstance(json.loads(response.content)["answer"], str)
    finally:
        provider.close()


def test_evidence_retrieval_searches_and_reads_the_timeline_read_only(settings, github):
    from app.services.evidence_retrieval import EvidenceRetriever

    project = load_projects_file(settings.projects_file)[0]
    issues = github.list_open_issues(project.repository).issues
    if not issues:
        pytest.skip(f"{project.repository} has no open issues to check.")
    result = EvidenceRetriever(github).retrieve(project, issues[0], open_issues=issues)
    assert result.status in {"complete", "partial", "skipped"}, result.messages
    assert "timeline" in result.sources_searched
    for query in result.queries:
        assert query.query.startswith(f"repo:{project.repository} is:")
    for candidate in result.candidates:
        assert candidate.number != issues[0].number
        assert candidate.url.lower().startswith(f"https://github.com/{project.repository.lower()}/")


def test_approval_gate_reads_issue_comments_read_only(settings, github):
    repository = load_projects_file(settings.projects_file)[0].repository
    issues = github.list_open_issues(repository).issues
    if not issues:
        pytest.skip(f"{repository} has no open issues to check.")
    issue = max(issues, key=lambda item: item.comments)
    comments = github.list_issue_comments(repository, issue.number)
    assert len(comments) == issue.comments
    for comment in comments:
        assert comment.url.lower().startswith(f"https://github.com/{repository.lower()}/issues/{issue.number}#")
        assert comment.updated_at >= comment.created_at


def test_github_graphql_reads_closing_references_and_project_status(settings):
    from app.adapters.github_graphql import GitHubGraphQLReader

    if not settings.github_token:
        pytest.skip("GraphQL needs GITHUB_TOKEN (a classic token with read:project).")
    project = load_projects_file(settings.projects_file)[0]
    reader = GitHubGraphQLReader(token=settings.github_token, api_url=settings.github_api_url,
                                 timeout_s=settings.github_timeout_s, verify=build_ssl_context(settings.ca_bundle))
    try:
        rest = GitHubRestReader(token=settings.github_token, api_url=settings.github_api_url,
                                verify=build_ssl_context(settings.ca_bundle))
        issues = rest.list_open_issues(project.repository).issues
        rest.close()
        if issues:
            for item in reader.closing_references(project.repository, issues[0].number):
                assert item.kind == "pr" and item.url.startswith(f"https://github.com/{project.repository}/")
        if project.board is None:
            pytest.skip("The first project has no GitHub Project URL configured.")
        info = reader.project_fields(project.board)
        assert {field.name for field in info.fields} >= set(project.board.field_names), info.fields
        for item in reader.project_items(project.board):
            assert item.project_number == project.board.number
    finally:
        reader.close()
