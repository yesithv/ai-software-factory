"""Shared test fixtures.

Network access is blocked for every test that is not marked `live`, so the default test run can
never reach (let alone write to) GitHub or Ollama.
"""

from __future__ import annotations

import json
import re
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

import pytest

from app import create_app
from app.config import Settings
from app.domain.errors import FactoryError, GitHubError
from app.ports.llm import ChatMessage, LLMHealth, LLMResponse
from app.schemas.approval import IssueComment
from app.schemas.evidence import GitHubItem, SearchResult, TimelineLinks
from app.schemas.issue import GitHubStatus, IssueListResult, IssueSnapshot, RateLimitInfo
from app.schemas.project_status import ProjectBoard, ProjectFieldInfo, ProjectInfo, ProjectItemStatus, TokenInfo
from app.services.evidence import normalize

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
    """In-memory GitHubReader (and EvidenceReader) used by route and service tests. It only reads."""

    # Every call name recorded in `calls`; all of them are reads.
    READ_CALLS = frozenset({"get", "list", "status", "search", "timeline", "commit_pulls", "item", "token_info",
                            "comments"})

    provider_name = "fake-github"

    def __init__(self, issues: list[IssueSnapshot] | None = None, *, auth_mode: str = "anonymous") -> None:
        self.issues = list(issues or [])
        self.error: FactoryError | None = None
        self._auth_mode = auth_mode
        self.calls: list[tuple] = []
        # Evidence sources: extra Issues/PRs (closed issues, pull requests), timelines and commit-to-PR links.
        self.items: dict[int, GitHubItem] = {}
        self.timelines: dict[int, TimelineLinks] = {}
        self.commit_pulls: dict[str, list[GitHubItem]] = {}
        self.search_error: FactoryError | None = None
        self.timeline_error: FactoryError | None = None
        self.incomplete_search = False
        # Approval Gate: Issue comments by Issue number, and an error to raise when they are read.
        self.comments: dict[int, list[IssueComment]] = {}
        self.comments_error: FactoryError | None = None
        self.token = (TokenInfo(configured=True, kind="classic", scopes=["read:project"], login="octocat")
                      if auth_mode == "token" else TokenInfo(configured=False))

    def token_info(self) -> TokenInfo:
        self.calls.append(("token_info",))
        return self.token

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

    # ------------------------------------------------------------------ evidence sources

    def _all_items(self, repository: str) -> dict[int, GitHubItem]:
        found = {issue.number: issue_item(issue) for issue in self.issues if issue.repository == repository}
        found.update({number: item for number, item in self.items.items() if item.repository == repository})
        return found

    def search_issues(self, repository: str, query: str, *, per_page: int = 30) -> SearchResult:
        self.calls.append(("search", repository, query))
        if self.search_error:
            raise self.search_error
        group = re.search(r"\(([^)]*)\)", query)
        terms = [normalize(term) for term in (group.group(1).split(" OR ") if group else [])]
        kind = "pr" if "is:pr" in query else "issue"
        matched = [
            item for item in sorted(self._all_items(repository).values(), key=lambda i: -i.number)
            if item.kind == kind and (kind == "issue" or item.merged_at)
            and any(term in normalize(f"{item.title} {item.body}") for term in terms)
        ]
        return SearchResult(query=query, items=matched[:per_page], total_count=len(matched),
                            incomplete_results=self.incomplete_search)

    def issue_timeline(self, repository: str, number: int) -> TimelineLinks:
        self.calls.append(("timeline", repository, number))
        if self.timeline_error:
            raise self.timeline_error
        return self.timelines.get(number, TimelineLinks())

    def pulls_for_commit(self, repository: str, sha: str) -> list[GitHubItem]:
        self.calls.append(("commit_pulls", repository, sha))
        return list(self.commit_pulls.get(sha, []))

    def get_item(self, repository: str, number: int) -> GitHubItem:
        self.calls.append(("item", repository, number))
        item = self._all_items(repository).get(number)
        if item is None:
            raise GitHubError(f"GitHub could not find issue #{number} in {repository}.", code="GITHUB_NOT_FOUND")
        return item

    def list_issue_comments(self, repository: str, number: int) -> list[IssueComment]:
        self.calls.append(("comments", repository, number))
        if self.comments_error:
            raise self.comments_error
        return list(self.comments.get(number, []))


def make_comment(comment_id: int, body: str, *, login: str | None = "yesithv", user_type: str | None = "User",
                 created_at: datetime | None = None, edited: bool = False, issue: int = 84,
                 repository: str = "octo/demo") -> IssueComment:
    created = created_at or datetime.now(timezone.utc) + timedelta(seconds=comment_id)
    return IssueComment(id=comment_id, author_login=login, author_type=user_type, body=body, created_at=created,
                        updated_at=created + timedelta(minutes=5) if edited else created,
                        url=f"https://github.com/{repository}/issues/{issue}#issuecomment-{comment_id}")


def issue_item(issue: IssueSnapshot) -> GitHubItem:
    return GitHubItem(repository=issue.repository, number=issue.number, kind="issue", title=issue.title,
                      body=issue.body, state=issue.state, url=issue.url, labels=list(issue.labels))


def make_item(number: int, title: str, body: str = "", *, kind: str = "issue", state: str = "closed",
              state_reason: str | None = None, merged: bool = False, repository: str = "octo/demo") -> GitHubItem:
    closed = datetime(2026, 12, 1, tzinfo=timezone.utc) if state == "closed" else None
    path = "pull" if kind == "pr" else "issues"
    return GitHubItem(repository=repository, number=number, kind=kind, title=title, body=body, state=state,
                      state_reason=state_reason, merged_at=closed if merged else None, closed_at=closed,
                      url=f"https://github.com/{repository}/{path}/{number}")


class FakeProjectReader:
    """In-memory GitHub Project reader (GraphQL stand-in). `items` maps issue number to its field values."""

    def __init__(self, items: dict[int, dict[str, str]] | None = None, *, repository: str = "octo/demo",
                 title: str = "Demo board", fields: tuple[str, ...] = ("Status", "Approval Type", "Approval Decision")):
        self.items = dict(items or {})
        self.repository = repository
        self.title = title
        self.fields = fields
        self.error: FactoryError | None = None
        self.calls: list[tuple] = []

    def _status(self, board: ProjectBoard, number: int, values: dict[str, str]) -> ProjectItemStatus:
        return ProjectItemStatus(project_number=board.number, project_title=self.title, project_url=board.url,
                                 owner_login=board.owner_login, repository=self.repository, issue_number=number,
                                 status=values.get("status"), approval_type=values.get("approval_type"),
                                 approval_decision=values.get("approval_decision"))

    def issue_project_items(self, repository: str, number: int, board: ProjectBoard) -> list[ProjectItemStatus]:
        self.calls.append(("issue", repository, number))
        if self.error:
            raise self.error
        values = self.items.get(number)
        return [self._status(board, number, values)] if values is not None and repository == self.repository else []

    def project_items(self, board: ProjectBoard) -> list[ProjectItemStatus]:
        self.calls.append(("list", board.number))
        if self.error:
            raise self.error
        return [self._status(board, number, values) for number, values in self.items.items()]

    def project_fields(self, board: ProjectBoard) -> ProjectInfo:
        self.calls.append(("fields", board.number))
        if self.error:
            raise self.error
        return ProjectInfo(number=board.number, title=self.title, url=board.url,
                           fields=[ProjectFieldInfo(name=name, data_type="SINGLE_SELECT") for name in self.fields])


def valid_analysis(**overrides) -> dict:
    """A schema-valid model answer for the fixture issue #84 ("Do not add more obstacles.")."""
    data = {
        "classification": "feature",
        "summary": "Replace lateral obstacles with jump obstacles without adding more obstacles.",
        "observed_facts": [
            {"statement": "The author asks to replace lateral obstacles.", "source_quote": "Replace lateral obstacles with jump obstacles"},
        ],
        "constraints": [
            {"quote": "Do not add more obstacles.", "meaning": "The total number of obstacles must not increase."},
        ],
        "missing_information": ["Which levels are affected?"],
        "suggested_acceptance_criteria": ["The number of obstacles per race does not increase."],
        "questions": ["Should the tutorial also change?"],
        "assumptions": ["Assumes the change applies to ordinary races."],
        "duplicate_candidates": [],
        "resolved_candidates": [],
        "confidence": "medium",
        "confidence_note": "The request is clear but lacks level details.",
        "recommendation": "needs_clarification",
        "recommendation_rationale": "Level scope is not specified.",
    }
    data.update(overrides)
    return data


class FakeLLMProvider:
    """Scripted LLMProvider. `responses` items are JSON strings, dicts or exceptions, consumed in order."""

    provider_name = "fake-llm"

    def __init__(self, responses: list | None = None, *, model: str = "fake-model:1b", health: LLMHealth | None = None):
        self.responses = list(responses) if responses is not None else [valid_analysis()]
        self._model = model
        self.health = health
        self.calls: list[list[ChatMessage]] = []
        self.health_checks = 0

    @property
    def model(self) -> str:
        return self._model

    def check_health(self) -> LLMHealth:
        self.health_checks += 1
        return self.health or LLMHealth(ok=True, provider=self.provider_name, base_url="http://127.0.0.1:11434",
                                        model=self._model, version="0.0-test", model_available=True,
                                        available_models=[self._model], message=f"Connected (fake) with {self._model}.")

    def complete_json(self, messages: Sequence[ChatMessage], schema: dict[str, Any]) -> LLMResponse:
        self.calls.append(list(messages))
        if not self.responses:
            raise AssertionError("FakeLLMProvider has no scripted responses left.")
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, BaseException):
            raise item
        content = json.dumps(item) if isinstance(item, dict) else str(item)
        return LLMResponse(content=content, model=self._model, duration_ms=5, finish_reason="stop")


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
def fake_llm() -> FakeLLMProvider:
    return FakeLLMProvider()


@pytest.fixture
def app(settings, fake_github, fake_llm):
    application = create_app(settings, github_reader=fake_github, llm_provider=fake_llm)
    yield application
    application.extensions["factory"].close()


@pytest.fixture
def client(app):
    return app.test_client()


def set_csrf(client) -> str:
    with client.session_transaction() as session:
        session["_csrf_token"] = CSRF_TEST_TOKEN
    return CSRF_TEST_TOKEN


def run_queued(app) -> int:
    """Process queued analyses in the test thread (the background thread is disabled in tests)."""
    return app.extensions["factory"].worker.run_pending()


def analyze(client, number: int = 84, *, wait: bool = True):
    """Click "Analyze issue" and, by default, let the worker finish the queued run."""
    token = set_csrf(client)
    response = client.post(f"/issues/{number}/analyze", data={"csrf_token": token})
    if wait:
        run_queued(client.application)
    return response
