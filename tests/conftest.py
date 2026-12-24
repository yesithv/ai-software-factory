"""Shared test fixtures.

Network access is blocked for every test that is not marked `live`, so the default test run can
never reach (let alone write to) GitHub or Ollama.
"""

from __future__ import annotations

import json
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import create_app
from app.config import Settings
from app.domain.errors import FactoryError, GitHubError
from app.schemas.issue import GitHubStatus, IssueListResult, IssueSnapshot, RateLimitInfo

CSRF_TEST_TOKEN = "test-csrf-token"

TEST_PROJECTS = {
    "projects": [
        {
            "slug": "demo",
            "name": "Demo Project",
            "repository": "octo/demo",
            "dev_branch": "dev",
            "stable_branch": "main",
            "stack": "flutter",
            "description": "First managed project used in tests.",
            "github_project_url": None,
            "max_batch_size": 5,
        },
        {
            "slug": "second",
            "name": "Second Project",
            "repository": "octo/second",
            "dev_branch": "develop",
            "stable_branch": "main",
            "stack": "python",
            "description": "Another repository, proving the Factory is not tied to one project.",
            "github_project_url": None,
            "max_batch_size": 3,
        },
    ]
}


def make_issue(
    number: int,
    title: str = "Sample issue",
    body: str = "Sample body",
    *,
    repository: str = "octo/demo",
    labels: tuple[str, ...] = (),
    state: str = "open",
    updated_at: datetime | None = None,
) -> IssueSnapshot:
    now = datetime.now(timezone.utc)
    return IssueSnapshot(
        repository=repository,
        number=number,
        title=title,
        body=body,
        url=f"https://github.com/{repository}/issues/{number}",
        labels=list(labels),
        state=state,
        author="octocat",
        comments=0,
        created_at=now - timedelta(days=3),
        updated_at=updated_at or now - timedelta(hours=number),
        retrieved_at=now,
        source_id=f"I_{number}",
    )


class FakeGitHubReader:
    """In-memory GitHubReader used by route and service tests."""

    provider_name = "fake-github"

    def __init__(self, issues: list[IssueSnapshot] | None = None, *, auth_mode: str = "anonymous") -> None:
        self.issues = list(issues or [])
        self.error: FactoryError | None = None
        self._auth_mode = auth_mode
        self.calls: list[tuple] = []

    @property
    def auth_mode(self) -> str:
        return self._auth_mode

    def list_open_issues(self, repository: str, *, force_refresh: bool = False) -> IssueListResult:
        self.calls.append(("list", repository, force_refresh))
        if self.error:
            raise self.error
        return IssueListResult(
            repository=repository,
            issues=[issue for issue in self.issues if issue.repository == repository and issue.state == "open"],
            fetched_at=datetime.now(timezone.utc),
            auth_mode=self.auth_mode,
            rate_limit=RateLimitInfo(limit=60, remaining=55),
        )

    def get_issue(self, repository: str, number: int) -> IssueSnapshot:
        self.calls.append(("get", repository, number))
        if self.error:
            raise self.error
        for issue in self.issues:
            if issue.repository == repository and issue.number == number:
                return issue
        raise GitHubError(f"GitHub could not find issue #{number} in {repository}.", code="GITHUB_NOT_FOUND")

    def check_status(self, repository: str | None = None) -> GitHubStatus:
        self.calls.append(("status", repository))
        if self.error:
            return GitHubStatus(ok=False, auth_mode=self.auth_mode, error_code=self.error.code, message=self.error.message)
        return GitHubStatus(
            ok=True,
            auth_mode=self.auth_mode,
            rate_limit=RateLimitInfo(limit=60, remaining=55),
            message=f"Connected to GitHub (fake). Repository {repository} is reachable.",
        )


@pytest.fixture(autouse=True)
def _block_network(request, monkeypatch):
    if request.node.get_closest_marker("live"):
        return

    def guard(*args, **kwargs):
        raise RuntimeError("Network access is disabled in offline tests. Mark the test with @pytest.mark.live.")

    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket.socket, "connect_ex", guard)
    monkeypatch.setattr(socket, "create_connection", guard)


@pytest.fixture
def projects_file(tmp_path: Path) -> Path:
    path = tmp_path / "projects.json"
    path.write_text(json.dumps(TEST_PROJECTS), encoding="utf-8")
    return path


@pytest.fixture
def settings(tmp_path: Path, projects_file: Path) -> Settings:
    return Settings(
        instance_path=tmp_path / "instance",
        projects_file=projects_file,
        secret_key="test-secret-key",
        github_token=None,
        start_worker=False,
        testing=True,
    )


@pytest.fixture
def issues() -> list[IssueSnapshot]:
    return [
        make_issue(84, "Replace lateral obstacles with jump obstacles", "Do not add more obstacles.", labels=("enhancement",)),
        make_issue(86, "Crash when pausing the game", "The app crashes on pause.", labels=("bug",)),
        make_issue(87, "Add a leaderboard", "Players want a leaderboard."),
        make_issue(5, "Second project issue", "Belongs to another repository.", repository="octo/second"),
    ]


@pytest.fixture
def fake_github(issues) -> FakeGitHubReader:
    return FakeGitHubReader(issues)


@pytest.fixture
def app(settings, fake_github):
    application = create_app(settings, github_reader=fake_github)
    yield application


@pytest.fixture
def client(app):
    return app.test_client()


def set_csrf(client) -> str:
    with client.session_transaction() as session:
        session["_csrf_token"] = CSRF_TEST_TOKEN
    return CSRF_TEST_TOKEN
