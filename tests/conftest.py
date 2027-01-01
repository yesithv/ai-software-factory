"""Shared test fixtures.

Network access is blocked for every test that is not marked `live`, so the default test run can
never reach (let alone write to) GitHub or Ollama.
"""

from __future__ import annotations

import json
import re
import socket
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

import pytest

from app import create_app
from app.config import Settings
from app.domain.errors import FactoryError, GitHubError
from app.ports.llm import ChatMessage, LLMHealth, LLMResponse
from app.schemas.approval import IssueComment
from app.schemas.evidence import GitHubItem, SearchResult, TimelineLinks
from app.schemas.issue import GitHubStatus, IssueListResult, IssueSnapshot, RateLimitInfo
from app.schemas.project_status import ProjectBoard, ProjectFieldInfo, ProjectInfo, ProjectItemStatus, TokenInfo
from app.schemas.promotion import CompareResult
from app.schemas.pull_request import CheckRun, PullRequestInfo
from app.services.development import process as process_module
from app.services.development.process import ProcessResult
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
                            "comments", "bot_user", "pulls", "pull", "branch", "check_runs", "branch_sha", "compare"})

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
        # Pull requests (Slice 9): pull requests by "owner:branch", by number, branches on GitHub, check runs by SHA.
        self.pull_requests: dict[str, list[PullRequestInfo]] = {}
        self.pulls_by_number: dict[int, PullRequestInfo] = {}
        self.remote_branches: set[str] = set()
        self.check_runs_by_sha: dict[str, list[CheckRun]] = {}
        # Promotions (Slice 10): branch head SHAs and comparisons keyed by "base...head".
        self.branch_shas: dict[str, str] = {}
        self.compares: dict[str, CompareResult] = {}
        self.token = (TokenInfo(configured=True, kind="classic", scopes=["read:project"], login="octocat")
                      if auth_mode == "token" else TokenInfo(configured=False))

    def token_info(self) -> TokenInfo:
        self.calls.append(("token_info",))
        return self.token

    def get_bot_user_id(self, app_slug: str) -> int:
        self.calls.append(("bot_user", app_slug))
        raise GitHubError("No bot user configured in the fake reader.", code="GITHUB_NOT_FOUND")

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

    def find_pull_requests(self, repository: str, head_owner: str, branch: str, *, base: str | None = None,
                           state: str = "all") -> list[PullRequestInfo]:
        self.calls.append(("pulls", repository, f"{head_owner}:{branch}"))
        found = self.pull_requests.get(f"{head_owner}:{branch}", [])
        return [pull for pull in found if (base is None or pull.base_ref == base)
                and (state == "all" or (pull.state == "open") == (state == "open"))]

    def get_pull_request(self, repository: str, number: int) -> PullRequestInfo:
        self.calls.append(("pull", repository, number))
        if number not in self.pulls_by_number:
            raise GitHubError(f"GitHub could not find pull request #{number}.", code="GITHUB_NOT_FOUND")
        return self.pulls_by_number[number]

    def branch_exists(self, repository: str, branch: str) -> bool:
        self.calls.append(("branch", repository, branch))
        return branch in self.remote_branches or branch in self.branch_shas

    def check_runs(self, repository: str, sha: str) -> list[CheckRun]:
        self.calls.append(("check_runs", repository, sha))
        return list(self.check_runs_by_sha.get(sha, []))

    def branch_sha(self, repository: str, branch: str) -> str | None:
        self.calls.append(("branch_sha", repository, branch))
        return self.branch_shas.get(branch) or ("f" * 40 if branch in self.remote_branches else None)

    def compare(self, repository: str, base: str, head: str) -> CompareResult:
        self.calls.append(("compare", repository, f"{base}...{head}"))
        if self.error:
            raise self.error
        key = f"{base}...{head}"
        if key not in self.compares:
            raise GitHubError(f"GitHub could not find the comparison {key}.", code="GITHUB_NOT_FOUND")
        return self.compares[key]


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


@pytest.fixture(autouse=True)
def _block_processes(request, monkeypatch):
    """Offline tests never start real programs (above all the Copilot CLI, which costs AI credits). A test can allow
    local programs by name with @pytest.mark.local_processes("git", "python")."""
    if request.node.get_closest_marker("live"):
        return
    marker = request.node.get_closest_marker("local_processes")
    allowed = frozenset(name.lower() for name in (marker.args if marker else ()))
    monkeypatch.setattr(process_module, "ALLOWED_EXECUTABLES_FOR_TESTS", allowed)


COPILOT_HELP = """Configuration Settings:

  `mode`: something else.
    - "manual"

  `model`: AI model to use for Copilot CLI.
    - "claude-sonnet-5.5"
    - "gpt-6-sol"

  `theme`: colors.
    - "dark"
"""


class FakeProcessRunner:
    """Scripted ProcessRunner. Handlers are keyed by executable name (git, copilot, claude, flutter) and receive a Call;
    they return a ProcessResult or (exit_code, stdout). Unscripted commands succeed with empty output."""

    TOOLS = {"copilot": r"C:\fake\copilot.exe", "claude": r"C:\fake\claude.exe",
             "git": r"C:\fake\git.exe", "flutter": r"C:\fake\flutter\bin\flutter.bat"}

    def __init__(self) -> None:
        self.calls: list[FakeCall] = []
        self.missing: set[str] = set()
        self.handlers: dict[str, Callable[[FakeCall], Any]] = {}
        self.versions = {"copilot": "GitHub Copilot CLI 1.0.129.", "claude": "2.1.358 (Claude Code)", "git": "git version 2.45.1.windows.1",
                         "flutter": '{"frameworkVersion": "3.44.8", "channel": "stable"}'}

    def which(self, name: str, env: dict[str, str]) -> str | None:
        stem = Path(name).stem.lower()
        return None if stem in self.missing else self.TOOLS.get(stem, rf"C:\fake\{name}.exe")

    def run(self, args, *, cwd, env, timeout_s, stdin_text=None, stdout_path=None, stderr_path=None,
            merge_stderr=False, on_start=None) -> ProcessResult:
        call = FakeCall(list(args), Path(cwd), dict(env), timeout_s, stdin_text, stdout_path, stderr_path)
        self.calls.append(call)
        stem = Path(args[0]).stem.lower()
        if stem in self.missing:
            return ProcessResult(exit_code=None, duration_ms=0, error=f"{args[0]} was not found on PATH.")
        if on_start:
            on_start(4242)
        handler = self.handlers.get(stem)
        if args[1:2] == ["--version"]:
            outcome = (0, self.versions.get(stem, ""))
        elif args[1:] == ["help", "config"]:
            outcome = (0, COPILOT_HELP)
        elif handler is not None:
            outcome = handler(call)
        else:
            outcome = (0, "")
        if not isinstance(outcome, ProcessResult):
            code, output = outcome
            outcome = ProcessResult(exit_code=code, duration_ms=7, stdout=output, pid=4242)
        if stdout_path is not None:
            Path(stdout_path).write_text(outcome.stdout, encoding="utf-8")
        if stderr_path is not None:
            Path(stderr_path).write_text(outcome.stderr, encoding="utf-8")
        return outcome

    def commands(self, stem: str) -> list[list[str]]:
        return [call.args for call in self.calls if Path(call.args[0]).stem.lower() == stem]


@dataclass
class FakeCall:
    args: list[str]
    cwd: Path
    env: dict[str, str]
    timeout_s: float
    stdin_text: str | None
    stdout_path: Path | None
    stderr_path: Path | None


@pytest.fixture
def fake_processes() -> FakeProcessRunner:
    return FakeProcessRunner()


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
        workspaces_dir=tmp_path / "workspaces",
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
def app(settings, fake_github, fake_llm, fake_processes):
    application = create_app(settings, github_reader=fake_github, llm_provider=fake_llm,
                             process_runner=fake_processes)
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
