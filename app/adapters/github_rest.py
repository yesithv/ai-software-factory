"""Read-only GitHub REST adapter (optional token, anonymous fallback for public repositories)."""

from __future__ import annotations

import re
import ssl
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote

import httpx

from ..domain.errors import GitHubError, ReadOnlyViolation
from ..logging_setup import get_logger
from ..schemas.approval import IssueComment
from ..schemas.evidence import GitHubItem, SearchResult, TimelineLinks
from ..schemas.issue import GitHubStatus, IssueListResult, IssueSnapshot, RateLimitInfo, RepositoryInfo
from ..schemas.project import validate_repository
from ..schemas.project_status import TokenInfo, token_kind
from ..schemas.promotion import CompareCommit, CompareResult
from ..schemas.pull_request import CheckRun, PullRequestInfo
from .tls import build_ssl_context, is_certificate_error

log = get_logger("github")

READ_ONLY_METHODS = frozenset({"GET", "HEAD"})
# Shared with the GitHub App writer (Slice 9), so both adapters speak the same API version.
GITHUB_ACCEPT = "application/vnd.github+json"
GITHUB_API_VERSION = "2022-11-28"
MAX_ISSUE_NUMBER = 2**31 - 1
USER_AGENT = "ai-software-factory/0.4 (read-only)"
# Search pacing defaults (GitHub allows 10 search requests/minute anonymously and 30 with a token).
SEARCH_PER_MINUTE_ANONYMOUS = 8
SEARCH_PER_MINUTE_TOKEN = 25
# A rate-limited evidence request is retried once, and only if GitHub asks to wait at most this long.
MAX_RATE_LIMIT_WAIT_S = 65.0
MAX_TIMELINE_PAGES = 3
# Approval checks read every comment of an Issue; with more than this many pages they fail closed.
MAX_COMMENT_PAGES = 10
COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
APP_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")


def _enforce_read_only(request: httpx.Request) -> None:
    if request.method.upper() not in READ_ONLY_METHODS:
        raise ReadOnlyViolation(
            f"Blocked GitHub {request.method} request to {request.url.path}: the Factory is read-only in v0.1."
        )


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


class SearchPacer:
    """Client-side pacing for the search API: at most `max_per_minute` requests in any 60-second window."""

    WINDOW_S = 60.0

    def __init__(self, max_per_minute: int, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.max_per_minute = max(1, max_per_minute)
        self._clock = clock
        self._sleep = sleep
        self._stamps: deque[float] = deque()
        self._lock = threading.Lock()

    def wait(self) -> float:
        """Block until another search request is allowed; return the seconds waited."""
        with self._lock:
            now = self._clock()
            self._trim(now)
            waited = 0.0
            if len(self._stamps) >= self.max_per_minute:
                waited = max(0.0, self._stamps[0] + self.WINDOW_S - now)
                if waited:
                    self._sleep(waited)
                now = max(self._clock(), now + waited)
                self._trim(now)
            self._stamps.append(now)
            return waited

    def _trim(self, now: float) -> None:
        while self._stamps and now - self._stamps[0] >= self.WINDOW_S:
            self._stamps.popleft()


def _same_repository(api_url: str | None, repository: str) -> bool:
    return bool(api_url) and api_url.lower().rstrip("/").endswith(f"/repos/{repository.lower()}")


def parse_timeline(events: list[Any], repository: str) -> TimelineLinks:
    """Keep the links GitHub reports for an Issue: same-repository cross-references and closing commits."""
    links = TimelineLinks()
    seen: set[int] = set()
    for event in events:
        if not isinstance(event, dict):
            continue
        kind = event.get("event")
        if kind == "cross-referenced":
            source = (event.get("source") or {}).get("issue")
            if not isinstance(source, dict) or not _same_repository(source.get("repository_url"), repository):
                continue
            try:
                item = issue_to_item(repository, source)
            except GitHubError:
                continue
            if item.number not in seen:
                seen.add(item.number)
                links.cross_references.append(item)
        elif kind == "closed" and event.get("commit_id"):
            sha = str(event["commit_id"])
            commit_url = event.get("commit_url")
            if commit_url and f"/repos/{repository.lower()}/commits/" not in str(commit_url).lower():
                continue  # closed by a commit in another repository
            if COMMIT_SHA_RE.match(sha) and sha not in links.closing_commits:
                links.closing_commits.append(sha)
    return links


def issue_to_item(repository: str, raw: dict[str, Any]) -> GitHubItem:
    """An Issue-API object (issues and pull requests share it) as a GitHubItem."""
    try:
        pull = raw.get("pull_request")
        number = int(raw["number"])
        return GitHubItem(
            repository=repository,
            number=number,
            kind="pr" if isinstance(pull, dict) else "issue",
            title=str(raw.get("title") or ""),
            body=str(raw.get("body") or ""),
            state=str(raw.get("state") or "unknown"),
            state_reason=raw.get("state_reason") or None,
            merged_at=_parse_dt(pull.get("merged_at")) if isinstance(pull, dict) else None,
            closed_at=_parse_dt(raw.get("closed_at")),
            url=str(raw.get("html_url") or f"https://github.com/{repository}/issues/{number}"),
            labels=[str(label.get("name")) for label in raw.get("labels") or [] if isinstance(label, dict)],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise GitHubError("GitHub returned an issue in an unexpected format.", code="GITHUB_UNAVAILABLE") from exc


def pull_to_item(repository: str, raw: dict[str, Any]) -> GitHubItem:
    """A Pull-Request-API object as a GitHubItem."""
    try:
        number = int(raw["number"])
        return GitHubItem(
            repository=repository,
            number=number,
            kind="pr",
            title=str(raw.get("title") or ""),
            body=str(raw.get("body") or ""),
            state=str(raw.get("state") or "unknown"),
            merged_at=_parse_dt(raw.get("merged_at")),
            closed_at=_parse_dt(raw.get("closed_at")),
            url=str(raw.get("html_url") or f"https://github.com/{repository}/pull/{number}"),
            labels=[str(label.get("name")) for label in raw.get("labels") or [] if isinstance(label, dict)],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise GitHubError("GitHub returned a pull request in an unexpected format.",
                          code="GITHUB_UNAVAILABLE") from exc


def pull_request_info(repository: str, raw: dict[str, Any]) -> PullRequestInfo:
    """A Pull-Request-API object as PullRequestInfo (state `merged` when GitHub reports a merge time)."""
    try:
        number = int(raw["number"])
        merged_at = _parse_dt(raw.get("merged_at"))
        state = "merged" if merged_at else ("closed" if raw.get("state") == "closed" else "open")
        head = raw.get("head") or {}
        base = raw.get("base") or {}
        return PullRequestInfo(number=number, url=str(raw.get("html_url") or
                                                      f"https://github.com/{repository}/pull/{number}"),
                               state=state, head_ref=str(head.get("ref") or ""), head_sha=str(head.get("sha") or ""),
                               base_ref=str(base.get("ref") or ""), merged_at=merged_at,
                               author_login=(raw.get("user") or {}).get("login"))
    except (KeyError, TypeError, ValueError) as exc:
        raise GitHubError("GitHub returned a pull request in an unexpected format.",
                          code="GITHUB_UNAVAILABLE") from exc


def compare_result(base: str, head: str, raw: dict[str, Any]) -> CompareResult:
    """A compare response (GET /repos/{owner}/{repo}/compare/{base}...{head}) as CompareResult."""
    try:
        commits = []
        for item in raw.get("commits") or []:
            if not isinstance(item, dict):
                continue
            commit = item.get("commit") or {}
            author = (item.get("author") or {}).get("login") or (commit.get("author") or {}).get("name")
            commits.append(CompareCommit(sha=str(item["sha"]), message=str(commit.get("message") or ""),
                                         author=str(author) if author else None))
        return CompareResult(base=base, head=head, status=str(raw.get("status") or "unknown"),
                             ahead_by=int(raw.get("ahead_by") or 0), behind_by=int(raw.get("behind_by") or 0),
                             total_commits=int(raw.get("total_commits") or len(commits)), commits=commits,
                             url=raw.get("html_url") or None)
    except (KeyError, TypeError, ValueError) as exc:
        raise GitHubError("GitHub returned a comparison in an unexpected format.", code="GITHUB_UNAVAILABLE") from exc


def comment_from_raw(raw: dict[str, Any]) -> IssueComment:
    """An Issue comment from the REST API. Malformed comments raise, so an approval check never skips one."""
    try:
        if not isinstance(raw, dict):
            raise TypeError("not an object")
        user = raw.get("user")
        user = user if isinstance(user, dict) else {}
        created_at = _parse_dt(raw["created_at"])
        updated_at = _parse_dt(raw["updated_at"])
        if created_at is None or updated_at is None:
            raise ValueError("missing timestamps")
        return IssueComment(
            id=int(raw["id"]),
            author_login=user.get("login") or None,
            author_type=user.get("type") or None,
            body=str(raw.get("body") or ""),
            created_at=created_at,
            updated_at=updated_at,
            url=str(raw.get("html_url") or ""),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise GitHubError("GitHub returned an Issue comment in an unexpected format.",
                          code="GITHUB_UNAVAILABLE") from exc


class GitHubRestReader:
    provider_name = "github-rest"

    def __init__(
        self,
        *,
        token: str | None = None,
        api_url: str = "https://api.github.com",
        timeout_s: float = 15.0,
        cache_ttl_s: int = 60,
        max_pages: int = 10,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        verify: ssl.SSLContext | bool | None = None,
        evidence_cache_ttl_s: int = 600,
        search_max_per_minute: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        headers = {
            "Accept": GITHUB_ACCEPT,
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": USER_AGENT,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._has_token = bool(token)
        self._token_kind = token_kind(token)
        self._cache_ttl_s = cache_ttl_s
        self._evidence_cache_ttl_s = evidence_cache_ttl_s
        self._max_pages = max_pages
        self._clock = clock
        self._sleep = sleep
        self._wall_clock = wall_clock
        self._cache: dict[str, tuple[float, IssueListResult]] = {}
        self._search_cache: dict[tuple[str, str, int], tuple[float, SearchResult]] = {}
        self._lock = threading.Lock()
        self._rate_limit: RateLimitInfo | None = None
        self._pacer = SearchPacer(
            search_max_per_minute or (SEARCH_PER_MINUTE_TOKEN if token else SEARCH_PER_MINUTE_ANONYMOUS),
            clock=clock, sleep=sleep,
        )
        self._client = httpx.Client(
            base_url=api_url,
            headers=headers,
            timeout=timeout_s,
            transport=transport,
            verify=build_ssl_context() if verify is None else verify,
            follow_redirects=True,
            event_hooks={"request": [_enforce_read_only]},
        )
        self._timeout_s = timeout_s

    @property
    def auth_mode(self) -> str:
        return "token" if self._has_token else "anonymous"

    @property
    def last_rate_limit(self) -> RateLimitInfo | None:
        return self._rate_limit

    @property
    def search_per_minute(self) -> int:
        return self._pacer.max_per_minute

    def close(self) -> None:
        self._client.close()

    # ------------------------------------------------------------------ public API

    def list_open_issues(self, repository: str, *, force_refresh: bool = False) -> IssueListResult:
        repository = self._validate_repository(repository)
        key = repository.lower()
        if not force_refresh and self._cache_ttl_s > 0:
            with self._lock:
                cached = self._cache.get(key)
            if cached and cached[0] > self._clock():
                return cached[1].model_copy(update={"from_cache": True})

        retrieved_at = _now()
        issues: list[IssueSnapshot] = []
        truncated = False
        params = {"state": "open", "per_page": 100, "sort": "updated", "direction": "desc"}
        for page in range(1, self._max_pages + 1):
            response = self._get(f"/repos/{repository}/issues", params={**params, "page": page}, repository=repository)
            data = self._json(response, list)
            for raw in data:
                if "pull_request" in raw:
                    continue
                issues.append(self._to_snapshot(repository, raw, retrieved_at))
            has_next = 'rel="next"' in response.headers.get("link", "")
            if not has_next:
                break
            if page == self._max_pages:
                truncated = True

        result = IssueListResult(
            repository=repository,
            issues=issues,
            fetched_at=retrieved_at,
            truncated=truncated,
            auth_mode=self.auth_mode,
            rate_limit=self._rate_limit,
        )
        if self._cache_ttl_s > 0:
            with self._lock:
                self._cache[key] = (self._clock() + self._cache_ttl_s, result)
        log.info("Listed %d open issues for %s", len(issues), repository, extra={"project": repository})
        return result

    def get_issue(self, repository: str, number: int) -> IssueSnapshot:
        repository = self._validate_repository(repository)
        if not isinstance(number, int) or not 1 <= number <= MAX_ISSUE_NUMBER:
            raise GitHubError(f"Invalid issue number: {number!r}.", code="INVALID_INPUT")
        response = self._get(f"/repos/{repository}/issues/{number}", repository=repository, issue=number)
        raw = self._json(response, dict)
        if "pull_request" in raw:
            raise GitHubError(f"#{number} is a pull request, not an issue.", code="GITHUB_NOT_FOUND")
        return self._to_snapshot(repository, raw, _now())

    def check_status(self, repository: str | None = None) -> GitHubStatus:
        authenticated_as = None
        try:
            rate = self._json(self._get("/rate_limit"), dict)
            core = (rate.get("resources") or {}).get("core") or {}
            self._rate_limit = RateLimitInfo(
                limit=core.get("limit"),
                remaining=core.get("remaining"),
                reset_at=datetime.fromtimestamp(core["reset"], tz=timezone.utc) if core.get("reset") else None,
            )
            if self._has_token:
                user = self._json(self._get("/user"), dict)
                authenticated_as = user.get("login")
            repo_info = None
            if repository:
                repository = self._validate_repository(repository)
                raw = self._json(self._get(f"/repos/{repository}", repository=repository), dict)
                repo_info = RepositoryInfo(
                    full_name=raw.get("full_name", repository),
                    html_url=raw.get("html_url", f"https://github.com/{repository}"),
                    private=bool(raw.get("private")),
                    default_branch=raw.get("default_branch"),
                    has_issues=bool(raw.get("has_issues", True)),
                )
        except GitHubError as exc:
            return GitHubStatus(
                ok=False,
                auth_mode=self.auth_mode,
                authenticated_as=authenticated_as,
                rate_limit=self._rate_limit,
                error_code=exc.code,
                message=exc.message,
            )
        mode_text = f"authenticated as {authenticated_as}" if authenticated_as else (
            "authenticated with a token" if self._has_token else "anonymous, public repositories only"
        )
        message = f"Connected to GitHub ({mode_text})."
        if repo_info:
            message += f" Repository {repo_info.full_name} is reachable."
            if not repo_info.has_issues:
                message += " Issues are disabled for this repository."
        return GitHubStatus(
            ok=True,
            auth_mode=self.auth_mode,
            authenticated_as=authenticated_as,
            rate_limit=self._rate_limit,
            repository=repo_info,
            message=message,
        )

    # ------------------------------------------------------------------ evidence (read-only)

    def token_info(self) -> TokenInfo:
        """Token type and the scopes GitHub reports for it (X-OAuth-Scopes); never the token value."""
        if not self._has_token:
            return TokenInfo(configured=False, kind="none")
        response = self._get("/user")
        header = response.headers.get("x-oauth-scopes")
        scopes = None if header is None else [scope.strip() for scope in header.split(",") if scope.strip()]
        login = self._json(response, dict).get("login")
        return TokenInfo(configured=True, kind=self._token_kind, scopes=scopes, login=login)

    def search_issues(self, repository: str, query: str, *, per_page: int = 30) -> SearchResult:
        """Run one `GET /search/issues` query (paced, cached per repository and query)."""
        repository = self._validate_repository(repository)
        if f"repo:{repository}".lower() not in query.lower():
            raise GitHubError("Evidence searches must be limited to the project repository.", code="INVALID_INPUT")
        per_page = max(1, min(int(per_page), 100))
        key = (repository.lower(), query, per_page)
        if self._evidence_cache_ttl_s > 0:
            with self._lock:
                cached = self._search_cache.get(key)
            if cached and cached[0] > self._clock():
                return cached[1].model_copy(update={"from_cache": True})

        self._pacer.wait()
        response = self._get_evidence("/search/issues", params={"q": query, "per_page": per_page},
                                      repository=repository)
        data = self._json(response, dict)
        raw_items = data.get("items")
        if not isinstance(raw_items, list):
            raise GitHubError("GitHub returned an unexpected search response.", code="GITHUB_UNAVAILABLE")
        result = SearchResult(
            query=query,
            items=[issue_to_item(repository, raw) for raw in raw_items if isinstance(raw, dict)],
            total_count=int(data.get("total_count") or 0),
            incomplete_results=bool(data.get("incomplete_results")),
        )
        if self._evidence_cache_ttl_s > 0:
            with self._lock:
                self._search_cache[key] = (self._clock() + self._evidence_cache_ttl_s, result)
        return result

    def issue_timeline(self, repository: str, number: int) -> TimelineLinks:
        repository = self._validate_repository(repository)
        self._validate_number(number)
        events: list[Any] = []
        for page in range(1, MAX_TIMELINE_PAGES + 1):
            response = self._get_evidence(f"/repos/{repository}/issues/{number}/timeline",
                                          params={"per_page": 100, "page": page}, repository=repository,
                                          issue=number)
            events += self._json(response, list)
            if 'rel="next"' not in response.headers.get("link", ""):
                break
        return parse_timeline(events, repository)

    def pulls_for_commit(self, repository: str, sha: str) -> list[GitHubItem]:
        repository = self._validate_repository(repository)
        if not COMMIT_SHA_RE.match(sha or ""):
            raise GitHubError(f"Invalid commit SHA: {sha!r}.", code="INVALID_INPUT")
        response = self._get_evidence(f"/repos/{repository}/commits/{sha}/pulls", repository=repository)
        pulls = []
        for raw in self._json(response, list):
            base_repo = ((raw.get("base") or {}).get("repo") or {}).get("full_name") if isinstance(raw, dict) else None
            if isinstance(raw, dict) and (base_repo is None or base_repo.lower() == repository.lower()):
                pulls.append(pull_to_item(repository, raw))
        return pulls

    def get_item(self, repository: str, number: int) -> GitHubItem:
        """An Issue or Pull Request by number (used for `#N` mentions in the analyzed Issue)."""
        repository = self._validate_repository(repository)
        self._validate_number(number)
        response = self._get_evidence(f"/repos/{repository}/issues/{number}", repository=repository, issue=number)
        return issue_to_item(repository, self._json(response, dict))

    # ------------------------------------------------------------------ approval gate (read-only)

    def list_issue_comments(self, repository: str, number: int) -> list[IssueComment]:
        """Every comment of an Issue, oldest first. Fails closed if there are more than the Factory reads."""
        repository = self._validate_repository(repository)
        self._validate_number(number)
        comments: list[IssueComment] = []
        for page in range(1, MAX_COMMENT_PAGES + 1):
            response = self._get(f"/repos/{repository}/issues/{number}/comments",
                                 params={"per_page": 100, "page": page}, repository=repository, issue=number)
            comments += [comment_from_raw(raw) for raw in self._json(response, list)]
            if 'rel="next"' not in response.headers.get("link", ""):
                return comments
        raise GitHubError(
            f"Issue #{number} has more comments than the Factory reads ({MAX_COMMENT_PAGES * 100}), so a later "
            "decision could be missed.", code="APPROVAL_COMMENTS_INCOMPLETE")

    # ------------------------------------------------------------------ pull requests (read-only, Slice 9)

    def get_bot_user_id(self, app_slug: str) -> int:
        if not APP_SLUG_RE.fullmatch(app_slug):
            raise GitHubError("Invalid GitHub App slug.", code="INVALID_INPUT")
        login = f"{app_slug}[bot]"
        path = f"/users/{login}"
        try:
            response = self._get(f"/users/{quote(login, safe='')}")
        except GitHubError as exc:
            context = f"GET {path}"
            if exc.status_code is not None:
                context += f", HTTP {exc.status_code}"
            message = "GitHub could not find the App's bot user." if exc.status_code == 404 else exc.message
            raise GitHubError(f"{message} ({context})", code=exc.code) from None
        try:
            user_id = self._json(response, dict).get("id")
        except GitHubError as exc:
            raise GitHubError(f"{exc.message} (GET {path}, HTTP {response.status_code})", code=exc.code) from None
        if type(user_id) is not int or user_id <= 0:
            raise GitHubError(f"GitHub did not return a valid bot user ID (GET {path}, HTTP {response.status_code}).")
        return user_id

    def find_pull_requests(self, repository: str, head_owner: str, branch: str, *, base: str | None = None,
                           state: str = "all") -> list[PullRequestInfo]:
        """Pull requests whose head is `<head_owner>:<branch>` (optionally only to `base`), in `state`."""
        repository = self._validate_repository(repository)
        if state not in {"open", "closed", "all"}:
            raise GitHubError(f"Invalid pull request state: {state!r}.", code="INVALID_INPUT")
        params: dict[str, Any] = {"head": f"{head_owner}:{branch}", "state": state, "per_page": 30}
        if base is not None:
            params["base"] = self._validate_ref(base)
        response = self._get(f"/repos/{repository}/pulls", repository=repository, params=params)
        return [pull_request_info(repository, raw) for raw in self._json(response, list) if isinstance(raw, dict)]

    def get_pull_request(self, repository: str, number: int) -> PullRequestInfo:
        repository = self._validate_repository(repository)
        self._validate_number(number)
        response = self._get(f"/repos/{repository}/pulls/{number}", repository=repository)
        return pull_request_info(repository, self._json(response, dict))

    def branch_exists(self, repository: str, branch: str) -> bool:
        """True when the repository on GitHub has this branch (GET returns 404 when it does not)."""
        repository = self._validate_repository(repository)
        if not BRANCH_NAME_RE.match(branch or ""):
            raise GitHubError(f"Invalid branch name: {branch!r}.", code="INVALID_INPUT")
        try:
            self._get(f"/repos/{repository}/git/ref/heads/{branch}", repository=repository)
        except GitHubError as exc:
            if exc.code == "GITHUB_NOT_FOUND":
                return False
            raise
        return True

    def check_runs(self, repository: str, sha: str) -> list[CheckRun]:
        """The check runs (CI jobs) GitHub reports for a commit."""
        repository = self._validate_repository(repository)
        if not COMMIT_SHA_RE.match(sha or ""):
            raise GitHubError(f"Invalid commit SHA: {sha!r}.", code="INVALID_INPUT")
        response = self._get(f"/repos/{repository}/commits/{sha}/check-runs", repository=repository,
                             params={"per_page": 100})
        runs = self._json(response, dict).get("check_runs")
        if not isinstance(runs, list):
            raise GitHubError("GitHub returned an unexpected check runs response.", code="GITHUB_UNAVAILABLE")
        return [CheckRun(name=str(raw.get("name") or "check"), status=str(raw.get("status") or "unknown"),
                         conclusion=raw.get("conclusion") or None, url=raw.get("html_url") or None)
                for raw in runs if isinstance(raw, dict)]

    # ------------------------------------------------------------------ promotions (read-only, Slice 10)

    def branch_sha(self, repository: str, branch: str) -> str | None:
        """The commit a branch points to on GitHub, or None when the branch does not exist (404)."""
        repository = self._validate_repository(repository)
        branch = self._validate_ref(branch)
        try:
            response = self._get(f"/repos/{repository}/git/ref/heads/{branch}", repository=repository)
        except GitHubError as exc:
            if exc.code == "GITHUB_NOT_FOUND":
                return None
            raise
        sha = (self._json(response, dict).get("object") or {}).get("sha")
        if not isinstance(sha, str) or not COMMIT_SHA_RE.match(sha):
            raise GitHubError(f"GitHub returned an unexpected reference for the branch {branch}.",
                              code="GITHUB_UNAVAILABLE")
        return sha

    def compare(self, repository: str, base: str, head: str) -> CompareResult:
        """What `head` has that `base` does not (and the reverse count), with up to 250 commits, oldest first."""
        repository = self._validate_repository(repository)
        base, head = self._validate_ref(base), self._validate_ref(head)
        response = self._get(f"/repos/{repository}/compare/{base}...{head}", repository=repository)
        return compare_result(base, head, self._json(response, dict))

    # ------------------------------------------------------------------ internals

    @staticmethod
    def _validate_ref(ref: str) -> str:
        """A branch name or commit SHA that is safe to put into a URL path."""
        if not BRANCH_NAME_RE.match(ref or "") or ".." in ref:
            raise GitHubError(f"Invalid branch name or commit: {ref!r}.", code="INVALID_INPUT")
        return ref
    @staticmethod
    def _validate_number(number: int) -> None:
        if not isinstance(number, int) or not 1 <= number <= MAX_ISSUE_NUMBER:
            raise GitHubError(f"Invalid issue number: {number!r}.", code="INVALID_INPUT")

    def _get_evidence(self, path: str, **kwargs: Any) -> httpx.Response:
        """GET with one retry when GitHub asks to wait a short time (Retry-After or X-RateLimit-Reset)."""
        try:
            return self._get(path, **kwargs)
        except GitHubError as exc:
            wait = getattr(exc, "retry_after_s", None)
            if exc.code != "GITHUB_RATE_LIMITED" or wait is None or wait > MAX_RATE_LIMIT_WAIT_S:
                raise
            log.warning("GitHub rate limit reached; retrying once in %.0f s", wait)
            self._sleep(wait)
            return self._get(path, **kwargs)

    @staticmethod
    def _validate_repository(repository: str) -> str:
        try:
            return validate_repository(repository)
        except ValueError as exc:
            raise GitHubError(f"Invalid repository identifier {repository!r}. {exc}", code="INVALID_INPUT") from exc

    def _get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        repository: str | None = None,
        issue: int | None = None,
    ) -> httpx.Response:
        try:
            response = self._client.get(path, params=params)
        except httpx.TimeoutException as exc:
            raise GitHubError(
                f"GitHub did not respond within {self._timeout_s:g} seconds.", code="GITHUB_UNAVAILABLE"
            ) from exc
        except httpx.HTTPError as exc:
            if is_certificate_error(exc):
                raise GitHubError(
                    "The TLS certificate presented for GitHub could not be verified. If your network inspects "
                    "HTTPS traffic, install its root certificate in the Windows certificate store or set "
                    "FACTORY_CA_BUNDLE to a PEM file that contains it.",
                    code="GITHUB_UNAVAILABLE",
                    detail=str(exc)[:300],
                ) from exc
            raise GitHubError(
                f"Could not connect to GitHub ({exc.__class__.__name__}).", code="GITHUB_UNAVAILABLE"
            ) from exc
        self._record_rate_limit(response)
        if response.status_code == 200:
            return response
        error = self._error_for(response, repository=repository, issue=issue)
        error.status_code = response.status_code
        raise error

    def _record_rate_limit(self, response: httpx.Response) -> None:
        headers = response.headers
        if "x-ratelimit-remaining" not in headers:
            return
        try:
            reset = headers.get("x-ratelimit-reset")
            self._rate_limit = RateLimitInfo(
                limit=int(headers.get("x-ratelimit-limit", "0")) or None,
                remaining=int(headers["x-ratelimit-remaining"]),
                reset_at=datetime.fromtimestamp(int(reset), tz=timezone.utc) if reset else None,
            )
        except ValueError:
            pass

    def _error_for(self, response: httpx.Response, *, repository: str | None, issue: int | None) -> GitHubError:
        status = response.status_code
        try:
            data = response.json()
            api_message = str(data.get("message", ""))[:300] if isinstance(data, dict) else ""
        except ValueError:
            api_message = ""
        detail = f"HTTP {status}" + (f": {api_message}" if api_message else "")
        target = f"issue #{issue} in {repository}" if issue else (f"repository {repository}" if repository else "GitHub")

        remaining = response.headers.get("x-ratelimit-remaining")
        retry_after = response.headers.get("retry-after")
        if status == 429 or (status == 403 and (remaining == "0" or retry_after is not None
                                                or "rate limit" in api_message.lower())):
            reset_text = ""
            if self._rate_limit and self._rate_limit.reset_at:
                reset_text = f" The limit resets at {self._rate_limit.reset_at.strftime('%H:%M UTC')}."
            error = GitHubError(f"GitHub rate limit exceeded.{reset_text}", code="GITHUB_RATE_LIMITED", detail=detail)
            error.retry_after_s = self._retry_after_seconds(retry_after, response.headers.get("x-ratelimit-reset"))
            return error
        if status == 401:
            message = (
                "GitHub rejected the configured token (it may be invalid or expired)."
                if self._has_token
                else "GitHub requires authentication for this request."
            )
            return GitHubError(message, code="GITHUB_AUTH_REQUIRED", detail=detail)
        if status == 403:
            return GitHubError(f"GitHub denied access to {target}.", code="GITHUB_FORBIDDEN", detail=detail)
        if status == 404:
            hint = "" if self._has_token else " If the repository is private, configure GITHUB_TOKEN."
            return GitHubError(f"GitHub could not find {target}.{hint}", code="GITHUB_NOT_FOUND", detail=detail)
        if status == 410:
            return GitHubError(f"{target[0].upper()}{target[1:]} is no longer available (issues may be disabled).",
                               code="GITHUB_NOT_FOUND", detail=detail)
        return GitHubError(f"GitHub returned an unexpected response (HTTP {status}).", code="GITHUB_UNAVAILABLE",
                           detail=detail)

    def _retry_after_seconds(self, retry_after: str | None, reset: str | None) -> float | None:
        if retry_after is not None:
            try:
                return max(0.0, float(retry_after))
            except ValueError:
                return None
        if reset is not None:
            try:
                return max(0.0, float(reset) - self._wall_clock()) + 1.0
            except ValueError:
                return None
        return None

    @staticmethod
    def _json(response: httpx.Response, expected: type) -> Any:
        try:
            data = response.json()
        except ValueError as exc:
            raise GitHubError("GitHub returned a response that is not valid JSON.", code="GITHUB_UNAVAILABLE") from exc
        if not isinstance(data, expected):
            raise GitHubError("GitHub returned an unexpected response format.", code="GITHUB_UNAVAILABLE")
        return data

    @staticmethod
    def _to_snapshot(repository: str, raw: dict[str, Any], retrieved_at: datetime) -> IssueSnapshot:
        try:
            return IssueSnapshot(
                repository=repository,
                number=int(raw["number"]),
                title=str(raw.get("title") or ""),
                body=str(raw.get("body") or ""),
                url=str(raw.get("html_url") or f"https://github.com/{repository}/issues/{raw['number']}"),
                labels=[str(label.get("name")) for label in raw.get("labels") or [] if isinstance(label, dict)],
                state=str(raw.get("state") or "unknown"),
                author=(raw.get("user") or {}).get("login"),
                comments=int(raw.get("comments") or 0),
                created_at=_parse_dt(raw.get("created_at")),
                updated_at=_parse_dt(raw.get("updated_at")) or retrieved_at,
                retrieved_at=retrieved_at,
                source_id=str(raw.get("node_id") or raw.get("id") or raw["number"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise GitHubError("GitHub returned an issue in an unexpected format.", code="GITHUB_UNAVAILABLE") from exc
