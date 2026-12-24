"""Read-only GitHub REST adapter (optional token, anonymous fallback for public repositories)."""

from __future__ import annotations

import ssl
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

import httpx

from ..domain.errors import GitHubError, ReadOnlyViolation
from ..logging_setup import get_logger
from ..schemas.issue import GitHubStatus, IssueListResult, IssueSnapshot, RateLimitInfo, RepositoryInfo
from ..schemas.project import validate_repository
from .tls import build_ssl_context, is_certificate_error

log = get_logger("github")

READ_ONLY_METHODS = frozenset({"GET", "HEAD"})
MAX_ISSUE_NUMBER = 2**31 - 1
USER_AGENT = "ai-software-factory/0.1 (read-only)"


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
    ) -> None:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._has_token = bool(token)
        self._cache_ttl_s = cache_ttl_s
        self._max_pages = max_pages
        self._clock = clock
        self._cache: dict[str, tuple[float, IssueListResult]] = {}
        self._lock = threading.Lock()
        self._rate_limit: RateLimitInfo | None = None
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

    # ------------------------------------------------------------------ internals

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
        raise self._error_for(response, repository=repository, issue=issue)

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
            api_message = str((response.json() or {}).get("message", ""))[:300]
        except ValueError:
            api_message = ""
        detail = f"HTTP {status}" + (f": {api_message}" if api_message else "")
        target = f"issue #{issue} in {repository}" if issue else (f"repository {repository}" if repository else "GitHub")

        remaining = response.headers.get("x-ratelimit-remaining")
        if status == 429 or (status == 403 and (remaining == "0" or "rate limit" in api_message.lower())):
            reset_text = ""
            if self._rate_limit and self._rate_limit.reset_at:
                reset_text = f" The limit resets at {self._rate_limit.reset_at.strftime('%H:%M UTC')}."
            return GitHubError(f"GitHub rate limit exceeded.{reset_text}", code="GITHUB_RATE_LIMITED", detail=detail)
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
