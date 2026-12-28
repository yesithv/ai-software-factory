"""GitHub App writer (Slice 9): the only code in the Factory that writes to GitHub.

Every request passes an allowlist before it is sent (an httpx request hook):

    GET  /app                                     App slug                       (App JWT)
    GET  /repos/{owner}/{repo}/installation       installation ID, permissions   (App JWT)
    GET  /users/{slug}[bot]                       bot user ID                    (App JWT)
    POST /app/installations/{id}/access_tokens    installation token             (App JWT)
    POST /repos/{owner}/{repo}/pulls              open the pull request          (installation token)

Anything else (other paths, PATCH, PUT, DELETE: merges, reviews, comments, labels, Projects) raises
WriteNotAllowed. The private key is read from disk only to sign a JWT and is never kept, logged or shown. JWTs and
installation tokens live in memory only and are dropped after one operation; log lines and error messages are
redacted (installation tokens are registered secrets, JWTs match the JWT and Bearer patterns).
The third write, the branch push, is the guarded `git push` in app.services.development.git.
"""

from __future__ import annotations

import re
import ssl
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

import httpx
import jwt

from ..domain.errors import GitHubError, WriteNotAllowed
from ..logging_setup import get_logger, redact, register_secret
from ..schemas.project import validate_repository
from ..schemas.pull_request import AppInstallation, PullRequestInfo
from .github_rest import GITHUB_ACCEPT, GITHUB_API_VERSION, pull_request_info
from .tls import build_ssl_context, is_certificate_error

log = get_logger("github.app")

USER_AGENT = "ai-software-factory/0.3 (github-app)"
JWT_BACKDATE_S = 60   # GitHub recommends iat 60 seconds in the past against clock drift
JWT_LIFETIME_S = 540  # exp at most 10 minutes after iat
_OWNER = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})"
_REPO = r"[A-Za-z0-9._-]{1,100}"
ALLOWED_REQUESTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GET", re.compile(r"^/app$")),
    ("GET", re.compile(rf"^/repos/{_OWNER}/{_REPO}/installation$")),
    ("GET", re.compile(r"^/users/[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})\[bot\]$")),
    ("POST", re.compile(r"^/app/installations/[1-9][0-9]{0,18}/access_tokens$")),
    ("POST", re.compile(rf"^/repos/{_OWNER}/{_REPO}/pulls$")),
)


def ensure_allowed_request(method: str, path: str) -> None:
    """Raise WriteNotAllowed unless (method, path) is on the writer's allowlist."""
    method = method.upper()
    path = unquote(path)
    if not any(method == allowed and pattern.match(path) for allowed, pattern in ALLOWED_REQUESTS):
        raise WriteNotAllowed(f"Blocked GitHub {method} request to {path}: not on the pull request allowlist.")


def app_jwt(client_id: str, key_path: Path, *, now: float | None = None) -> str:
    """An RS256 App JWT: iat 60 s in the past, exp 9 minutes ahead, iss = the App's client ID."""
    issued = int(time.time() if now is None else now)
    try:
        key = Path(key_path).read_bytes()
    except OSError as exc:
        raise GitHubError("The GitHub App private key file could not be read.", code="PULL_REQUEST_NOT_READY",
                          detail=exc.__class__.__name__) from None
    try:
        token = jwt.encode({"iat": issued - JWT_BACKDATE_S, "exp": issued + JWT_LIFETIME_S, "iss": client_id},
                           key, algorithm="RS256")
    except Exception as exc:  # never include the library's message: it could quote the key
        raise GitHubError("The GitHub App private key could not be used to sign (it must be the App's RSA private "
                          "key in PEM format).", code="PULL_REQUEST_NOT_READY",
                          detail=exc.__class__.__name__) from None
    finally:
        key = b""
    # Not added to the registered secrets (that set would grow with every JWT): the log filter's JWT and Bearer
    # patterns redact it, and it expires after 9 minutes.
    return token


class GitHubAppWriter:
    provider_name = "github-app"

    def __init__(self, *, client_id: str | None, private_key_path: Path | None,
                 api_url: str = "https://api.github.com", timeout_s: float = 15.0,
                 transport: httpx.BaseTransport | None = None, verify: ssl.SSLContext | bool | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.client_id = client_id
        self.private_key_path = private_key_path
        self._clock = clock
        self._timeout_s = timeout_s
        self._prefix = urlparse(api_url).path.rstrip("/")
        self._client = httpx.Client(
            base_url=api_url,
            headers={"Accept": GITHUB_ACCEPT, "X-GitHub-Api-Version": GITHUB_API_VERSION, "User-Agent": USER_AGENT},
            timeout=timeout_s,
            transport=transport,
            verify=build_ssl_context() if verify is None else verify,
            follow_redirects=False,
            event_hooks={"request": [self._enforce_allowlist]},
        )

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.private_key_path)

    def close(self) -> None:
        self._client.close()

    # ------------------------------------------------------------------ discovery (GET, App JWT)

    def discover(self, repository: str) -> AppInstallation:
        repository = self._repository(repository)
        token = self._jwt()
        app = self._json(self._request("GET", "/app", token, what="the GitHub App"), dict)
        slug = str(app.get("slug") or "")
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", slug):
            raise GitHubError("GitHub returned an unexpected App slug.", code="GITHUB_UNAVAILABLE")
        installation = self._json(self._request("GET", f"/repos/{repository}/installation", token,
                                                what=f"the App installation on {repository}"), dict)
        user = self._json(self._request("GET", f"/users/{slug}[bot]", token, what=f"the user {slug}[bot]"), dict)
        try:
            return AppInstallation(
                slug=slug, bot_user_id=int(user["id"]), installation_id=int(installation["id"]),
                permissions={str(name): str(level) for name, level in (installation.get("permissions") or {}).items()},
                repository_selection=str(installation.get("repository_selection") or "unknown"))
        except (KeyError, TypeError, ValueError) as exc:
            raise GitHubError("GitHub returned the App installation in an unexpected format.",
                              code="GITHUB_UNAVAILABLE") from exc

    # ------------------------------------------------------------------ writes

    def mint_token(self, installation: AppInstallation, repository: str) -> str:
        """A fresh installation token limited to this repository, Contents and Pull requests (write). The caller
        keeps it in memory for one operation only. Tokens may use the longer format, so its length is not checked."""
        repository = self._repository(repository)
        body = {"repositories": [repository.split("/", 1)[1]],
                "permissions": {"contents": "write", "pull_requests": "write"}}
        response = self._request("POST", f"/app/installations/{installation.installation_id}/access_tokens",
                                 self._jwt(), json=body, expected=(201,), what="an installation token")
        token = self._json(response, dict).get("token")
        if not isinstance(token, str) or not token:
            raise GitHubError("GitHub did not return an installation token.", code="GITHUB_UNAVAILABLE")
        register_secret(token)
        return token

    def create_pull_request(self, repository: str, token: str, *, head: str, base: str, title: str,
                            body: str) -> PullRequestInfo:
        repository = self._repository(repository)
        response = self._request("POST", f"/repos/{repository}/pulls", token, expected=(201,), what="the pull request",
                                 json={"title": title, "head": head, "base": base, "body": body, "draft": False})
        return pull_request_info(repository, self._json(response, dict))

    # ------------------------------------------------------------------ internals

    def _enforce_allowlist(self, request: httpx.Request) -> None:
        path = request.url.path
        if self._prefix and path.startswith(self._prefix):
            path = path[len(self._prefix):]
        ensure_allowed_request(request.method, path)

    def _jwt(self) -> str:
        if not self.configured:
            raise GitHubError("The GitHub App is not configured (FACTORY_GITHUB_APP_CLIENT_ID and "
                              "FACTORY_GITHUB_APP_PRIVATE_KEY_PATH).", code="PULL_REQUEST_NOT_READY")
        return app_jwt(self.client_id, self.private_key_path, now=self._clock())

    @staticmethod
    def _repository(repository: str) -> str:
        try:
            return validate_repository(repository)
        except ValueError as exc:
            raise GitHubError(f"Invalid repository identifier {repository!r}.", code="INVALID_INPUT") from exc

    def _request(self, method: str, path: str, credential: str, *, what: str, json: Any = None,
                 expected: tuple[int, ...] = (200,)) -> httpx.Response:
        try:
            response = self._client.request(method, path, json=json,
                                            headers={"Authorization": f"Bearer {credential}"})
        except httpx.TimeoutException as exc:
            raise GitHubError(f"GitHub did not respond within {self._timeout_s:g} seconds.",
                              code="GITHUB_UNAVAILABLE") from exc
        except httpx.HTTPError as exc:
            if is_certificate_error(exc):
                raise GitHubError("The TLS certificate presented for GitHub could not be verified. Set "
                                  "FACTORY_CA_BUNDLE if your network inspects HTTPS traffic.",
                                  code="GITHUB_UNAVAILABLE") from exc
            raise GitHubError(f"Could not connect to GitHub ({exc.__class__.__name__}).",
                              code="GITHUB_UNAVAILABLE") from exc
        if response.status_code in expected:
            return response
        raise self._error(response, what)

    @staticmethod
    def _error(response: httpx.Response, what: str) -> GitHubError:
        status = response.status_code
        try:
            data = response.json() or {}
            message = str(data.get("message", ""))
            details = " ".join(str(item.get("message", "")) for item in data.get("errors") or [] if isinstance(item, dict))
        except (ValueError, AttributeError):
            message, details = "", ""
        detail = redact(f"HTTP {status}" + (f": {message}" if message else "") + (f" ({details})" if details else ""))[:400]
        if status == 401:
            error = GitHubError(f"GitHub rejected the App credentials while reading {what}.",
                                code="GITHUB_APP_AUTH_FAILED", detail=detail)
        elif status == 404:
            error = GitHubError(f"GitHub could not find {what}. Check that the App is installed on the repository.",
                                code="PULL_REQUEST_NOT_READY", detail=detail)
        elif status == 403:
            error = GitHubError(f"GitHub denied access to {what}. Check the App's permissions.",
                                code="GITHUB_FORBIDDEN", detail=detail)
        elif status == 422:
            error = GitHubError(f"GitHub refused {what}: {redact(details or message)[:300]}",
                                code="PULL_REQUEST_FAILED", detail=detail)
        else:
            error = GitHubError(f"GitHub returned an unexpected response (HTTP {status}) for {what}.",
                                code="GITHUB_UNAVAILABLE", detail=detail)
        error.status_code = status
        return error

    @staticmethod
    def _json(response: httpx.Response, expected: type) -> Any:
        try:
            data = response.json()
        except ValueError as exc:
            raise GitHubError("GitHub returned a response that is not valid JSON.", code="GITHUB_UNAVAILABLE") from exc
        if not isinstance(data, expected):
            raise GitHubError("GitHub returned an unexpected response format.", code="GITHUB_UNAVAILABLE")
        return data
