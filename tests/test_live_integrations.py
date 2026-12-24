"""Opt-in checks against the real GitHub REST API and the local Ollama (``pytest -m live``).

They use the application's .env configuration and only read: the first registered project's open issues are
listed and one is fetched again, and Ollama answers one tiny structured-output request.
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
