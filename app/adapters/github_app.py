"""GitHub App writer (Slice 9): the only code in the Factory that writes to GitHub.

Every request passes an allowlist before it is sent (an httpx request hook):

    GET  /app                                     App slug                       (App JWT)
    GET  /repos/{owner}/{repo}/installation       installation ID, permissions   (App JWT)
    POST /app/installations/{id}/access_tokens    installation token             (App JWT)
    POST /repos/{owner}/{repo}/pulls              open the pull request          (installation token)

The token request must name only the project's repository and at most Contents and Pull requests. The pull request's
JSON body must have (head, base) = (`factory/issue-<n>-<hash8>`, development branch) or (development branch, stable
branch) of the project that manages the repository (Slice 10); anything else raises WriteNotAllowed before it is sent.
The bot user ID is read separately through the read-only REST adapter. Anything else (other paths,
PATCH, PUT, DELETE: merges, reviews, comments, labels, Projects) raises
WriteNotAllowed. The private key is read from disk only to sign a JWT and is never kept, logged or shown. JWTs and
installation tokens live in memory only and are dropped after one operation; log lines and error messages are
redacted (installation tokens are registered secrets, JWTs match the JWT and Bearer patterns).
The third write, the branch push, is the guarded `git push` in app.services.development.git.
"""

from __future__ import annotations

import json as jsonlib
import re
import ssl
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

import httpx
import jwt

from ..domain.errors import GitHubError, WriteNotAllowed
from ..logging_setup import redact, register_secret
from ..schemas.project import validate_repository
from ..schemas.pull_request import AppInstallation, InstallationToken, PullRequestInfo
from .github_rest import APP_SLUG_RE, GITHUB_ACCEPT, GITHUB_API_VERSION, pull_request_info
from .tls import build_ssl_context, is_certificate_error

USER_AGENT = "ai-software-factory/0.4 (github-app)"
JWT_BACKDATE_S = 60   # GitHub recommends iat 60 seconds in the past against clock drift
JWT_LIFETIME_S = 540  # exp at most 10 minutes after iat
_TOKEN_ENDPOINT = re.compile(r"/app/installations/[1-9][0-9]{0,18}/access_tokens")
_AUTH_SCOPE = "factory.github_app.auth_scope"
FACTORY_HEAD_RE = re.compile(r"factory/issue-[1-9][0-9]{0,9}-[0-9a-f]{8}")
# The widest installation token the Factory ever asks for (development pull requests: push the branch and open it).
TOKEN_PERMISSIONS = {"contents": "write", "pull_requests": "write"}
# A promotion only opens a pull request between existing branches (least privilege).
PROMOTION_TOKEN_PERMISSIONS = {"pull_requests": "write"}


@dataclass(frozen=True)
class _AuthScope:
    repository: str
    app_jwt_auth: bool
    branches: tuple[str, str] | None = None  # (development, stable) of the project, for POST pulls


def ensure_allowed_request(method: str, path: str, *, repository: str, app_jwt_auth: bool) -> None:
    """Check the exact endpoints for this credential and the active project's repository."""
    if app_jwt_auth:
        allowed = ((method == "GET" and path in ("/app", f"/repos/{repository}/installation"))
                   or (method == "POST" and _TOKEN_ENDPOINT.fullmatch(path) is not None))
    else:
        allowed = method == "POST" and path == f"/repos/{repository}/pulls"
    if not allowed:
        raise WriteNotAllowed(f"Blocked GitHub {method} request to {path.partition('?')[0]}: "
                              "not on the pull request allowlist.")


def ensure_allowed_pull(head: object, base: object, *, dev_branch: str, stable_branch: str) -> None:
    """The only pull requests the Factory opens: `factory/issue-<n>-<hash8>` → development branch (Slice 9) and
    development branch → stable branch (the promotion, Slice 10)."""
    allowed = (isinstance(head, str) and isinstance(base, str) and bool(dev_branch) and bool(stable_branch)
               and dev_branch != stable_branch
               and ((FACTORY_HEAD_RE.fullmatch(head) is not None and base == dev_branch)
                    or (head == dev_branch and base == stable_branch)))
    if not allowed:
        raise WriteNotAllowed(f"Blocked pull request from {str(head)[:100]!r} to {str(base)[:100]!r}: only "
                              f"factory/issue-<n>-<hash8> → {dev_branch} and {dev_branch} → {stable_branch} are "
                              "allowed.")


def ensure_allowed_permissions(permissions: Mapping[str, str]) -> dict[str, str]:
    """A non-empty subset of Contents and Pull requests (read or write); nothing else is ever requested."""
    checked = {str(name): str(level) for name, level in (permissions or {}).items()}
    if not checked or any(name not in TOKEN_PERMISSIONS or level not in ("read", "write")
                          for name, level in checked.items()):
        raise WriteNotAllowed(f"Blocked installation token request with permissions {sorted(checked)}: only "
                              "contents and pull_requests may be requested.")
    return checked


def _ensure_allowed_token_body(body: object, repository: str) -> None:
    if (not isinstance(body, dict) or set(body) != {"repositories", "permissions"}
            or body["repositories"] != [repository.split("/", 1)[1]] or not isinstance(body["permissions"], dict)):
        raise WriteNotAllowed("Blocked installation token request: it must name only the project's repository.")
    ensure_allowed_permissions(body["permissions"])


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
                 get_bot_user_id: Callable[[str], int],
                 project_branches: Callable[[str], tuple[str, str] | None],
                 api_url: str = "https://api.github.com", timeout_s: float = 15.0,
                 transport: httpx.BaseTransport | None = None, verify: ssl.SSLContext | bool | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.client_id = client_id
        self.private_key_path = private_key_path
        self._get_bot_user_id = get_bot_user_id
        self._project_branches = project_branches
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

    # ------------------------------------------------------------------ discovery (GET)

    def discover(self, repository: str) -> AppInstallation:
        repository = self._repository(repository)
        token = self._jwt()
        scope = _AuthScope(repository, app_jwt_auth=True)
        app = self._json(self._request("GET", "/app", token, scope, what="the GitHub App"), dict)
        slug = str(app.get("slug") or "")
        if not APP_SLUG_RE.fullmatch(slug):
            raise GitHubError("GitHub returned an unexpected App slug (GET /app, HTTP 200).")
        installation = self._json(self._request("GET", f"/repos/{repository}/installation", token, scope,
                                                what=f"the App installation on {repository}"), dict)
        try:
            installation_id = int(installation["id"])
            permissions = {str(name): str(level) for name, level in (installation.get("permissions") or {}).items()}
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise GitHubError("GitHub returned the App installation in an unexpected format "
                              f"(GET /repos/{repository}/installation, HTTP 200).") from exc
        return AppInstallation(slug=slug, bot_user_id=self._get_bot_user_id(slug), installation_id=installation_id,
                               permissions=permissions,
                               repository_selection=str(installation.get("repository_selection") or "unknown"))

    # ------------------------------------------------------------------ writes

    def mint_token(self, installation: AppInstallation, repository: str, *,
                   permissions: Mapping[str, str] | None = None) -> InstallationToken:
        """A fresh installation token limited to this repository and `permissions` (by default Contents and Pull
        requests, write; a promotion asks for Pull requests only). The caller keeps it in memory for one operation
        only. Tokens may use the longer format, so its length is not checked."""
        repository = self._repository(repository)
        body = {"repositories": [repository.split("/", 1)[1]],
                "permissions": ensure_allowed_permissions(TOKEN_PERMISSIONS if permissions is None else permissions)}
        response = self._request("POST", f"/app/installations/{installation.installation_id}/access_tokens",
                                 self._jwt(), _AuthScope(repository, app_jwt_auth=True),
                                 json=body, expected=(201,), what="an installation token")
        token = self._json(response, dict).get("token")
        if not isinstance(token, str) or not token:
            raise GitHubError("GitHub did not return an installation token.", code="GITHUB_UNAVAILABLE")
        register_secret(token)
        return InstallationToken(repository, token)

    def create_pull_request(self, repository: str, token: InstallationToken, *, head: str, base: str, title: str,
                            body: str) -> PullRequestInfo:
        repository = self._repository(repository)
        if not isinstance(token, InstallationToken) or token.repository != repository:
            raise WriteNotAllowed("Opening a pull request requires an installation token scoped to this repository.")
        branches = self._branches(repository)
        ensure_allowed_pull(head, base, dev_branch=branches[0], stable_branch=branches[1])
        response = self._request("POST", f"/repos/{repository}/pulls", token.value,
                                 _AuthScope(token.repository, app_jwt_auth=False, branches=branches),
                                 expected=(201,), what="the pull request",
                                 json={"title": title, "head": head, "base": base, "body": body, "draft": False})
        return pull_request_info(repository, self._json(response, dict))

    # ------------------------------------------------------------------ internals

    def _branches(self, repository: str) -> tuple[str, str]:
        branches = self._project_branches(repository)
        if not branches or len(branches) != 2 or not all(isinstance(name, str) and name for name in branches):
            raise WriteNotAllowed(f"Blocked pull request on {repository}: no configured project manages it.")
        return branches[0], branches[1]

    def _enforce_allowlist(self, request: httpx.Request) -> None:
        path = request.url.raw_path.decode("ascii")
        if self._prefix and path.startswith(f"{self._prefix}/"):
            path = path[len(self._prefix):]
        scope = request.extensions.get(_AUTH_SCOPE)
        if not isinstance(scope, _AuthScope):
            raise WriteNotAllowed("Blocked GitHub App request without a credential scope.")
        ensure_allowed_request(request.method, path, repository=scope.repository, app_jwt_auth=scope.app_jwt_auth)
        if request.method != "POST":
            return
        try:
            body = jsonlib.loads(request.content or b"null")
        except ValueError:
            raise WriteNotAllowed(f"Blocked GitHub POST request to {path}: the body is not JSON.") from None
        if scope.app_jwt_auth:
            _ensure_allowed_token_body(body, scope.repository)
            return
        if scope.branches is None or not isinstance(body, dict):
            raise WriteNotAllowed(f"Blocked GitHub POST request to {path}: no project branches to check it against.")
        ensure_allowed_pull(body.get("head"), body.get("base"), dev_branch=scope.branches[0],
                            stable_branch=scope.branches[1])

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

    def _request(self, method: str, path: str, credential: str, scope: _AuthScope, *, what: str, json: Any = None,
                 expected: tuple[int, ...] = (200,)) -> httpx.Response:
        try:
            response = self._client.request(method, path, json=json,
                                            headers={"Authorization": f"Bearer {credential}"},
                                            extensions={_AUTH_SCOPE: scope})
        except httpx.TimeoutException as exc:
            raise GitHubError(f"GitHub did not respond to {method} {path} within {self._timeout_s:g} seconds.",
                              code="GITHUB_UNAVAILABLE") from exc
        except httpx.HTTPError as exc:
            if is_certificate_error(exc):
                raise GitHubError(f"The TLS certificate presented for GitHub ({method} {path}) could not be verified. Set "
                                  "FACTORY_CA_BUNDLE if your network inspects HTTPS traffic.",
                                  code="GITHUB_UNAVAILABLE") from exc
            raise GitHubError(f"Could not connect to GitHub for {method} {path} ({exc.__class__.__name__}).",
                              code="GITHUB_UNAVAILABLE") from exc
        if response.status_code in expected:
            return response
        raise self._error(response, what)

    @staticmethod
    def _error(response: httpx.Response, what: str) -> GitHubError:
        status = response.status_code
        context = f"{response.request.method} {response.request.url.path}, HTTP {status}"
        try:
            data = response.json() or {}
            message = str(data.get("message", ""))
            details = " ".join(str(item.get("message", "")) for item in data.get("errors") or [] if isinstance(item, dict))
        except (ValueError, AttributeError):
            message, details = "", ""
        detail = redact(context + (f": {message}" if message else "") + (f" ({details})" if details else ""))[:400]
        if status == 401:
            error = GitHubError(f"GitHub rejected the App credentials for {what} ({context}).",
                                code="GITHUB_APP_AUTH_FAILED", detail=detail)
        elif status == 404:
            error = GitHubError(f"GitHub could not find {what} ({context}). Check that the App is installed on the repository.",
                                code="PULL_REQUEST_NOT_READY", detail=detail)
        elif status == 403:
            error = GitHubError(f"GitHub denied access to {what} ({context}). Check the App's permissions.",
                                code="GITHUB_FORBIDDEN", detail=detail)
        elif status == 422:
            error = GitHubError(f"GitHub refused {what} ({context}): {redact(details or message)[:300]}",
                                code="PULL_REQUEST_FAILED", detail=detail)
        else:
            error = GitHubError(f"GitHub returned an unexpected response for {what} ({context}).",
                                code="GITHUB_UNAVAILABLE", detail=detail)
        error.status_code = status
        return error

    @staticmethod
    def _json(response: httpx.Response, expected: type) -> Any:
        context = f"{response.request.method} {response.request.url.path}, HTTP {response.status_code}"
        try:
            data = response.json()
        except ValueError as exc:
            raise GitHubError(f"GitHub returned a response that is not valid JSON ({context}).") from exc
        if not isinstance(data, expected):
            raise GitHubError(f"GitHub returned an unexpected response format ({context}).")
        return data
