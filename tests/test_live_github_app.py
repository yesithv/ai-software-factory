"""Opt-in live readiness check of the GitHub App (Slice 9): discovery plus minting one installation token.
It writes nothing to the repository: no push, no branch, no pull request. Run it only on purpose:

    $env:FACTORY_LIVE_GITHUB_APP = "1"
    .\\.venv\\Scripts\\python.exe -m pytest -m live tests\\test_live_github_app.py -rA
    Remove-Item Env:FACTORY_LIVE_GITHUB_APP

It reads FACTORY_GITHUB_APP_CLIENT_ID and FACTORY_GITHUB_APP_PRIVATE_KEY_PATH from .env and checks the first project
of the registry seed file. The token is kept in memory only and is never printed.
"""

from __future__ import annotations

import os

import pytest
from dotenv import load_dotenv

from app.adapters.github_app import GitHubAppWriter
from app.adapters.github_rest import GitHubRestReader
from app.adapters.tls import build_ssl_context
from app.config import PROJECT_ROOT, load_settings
from app.logging_setup import forget_secret
from app.services.project_service import load_projects_file
from app.services.pull_request.readiness import PullRequestReadinessProbe

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("FACTORY_LIVE_GITHUB_APP") != "1",
                       reason="Set FACTORY_LIVE_GITHUB_APP=1 to check the GitHub App against GitHub (read-only, plus "
                              "one installation token)."),
]


def test_github_app_is_ready_and_can_mint_one_token():
    load_dotenv(PROJECT_ROOT / ".env", override=False)
    settings = load_settings()
    project = load_projects_file(settings.projects_file)[0]
    verify = build_ssl_context(settings.ca_bundle)
    reader = GitHubRestReader(token=settings.github_token, api_url=settings.github_api_url,
                              timeout_s=settings.github_timeout_s, verify=verify)
    writer = GitHubAppWriter(client_id=settings.github_app_client_id,
                             private_key_path=settings.github_app_private_key_path, api_url=settings.github_api_url,
                             get_bot_user_id=reader.get_bot_user_id, timeout_s=settings.github_timeout_s, verify=verify,
                             project_branches=lambda repository: (project.dev_branch, project.stable_branch)
                             if repository.lower() == project.repository.lower() else None)
    try:
        readiness = PullRequestReadinessProbe(writer, settings).check(project)
        assert readiness.ok, readiness.reason
        installation = readiness.installation
        assert installation.bot_login == f"{installation.slug}[bot]"
        print(f"\nReady: {installation.bot_login} on {project.repository} "
              f"(installation {installation.installation_id}, {installation.repository_selection} repositories); "
              f"warnings: {[item.text for item in readiness.warnings] or 'none'}")
        token = writer.mint_token(installation, project.repository)
        try:
            assert token.value  # never printed; tokens may use the longer format, so the length is not checked
        finally:
            forget_secret(token.value)
    finally:
        writer.close()
        reader.close()
