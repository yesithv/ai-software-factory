"""Slice 9: pull requests to the development branch with the GitHub App.

Offline: App endpoints and bot lookup use httpx.MockTransport, other reads come from FakeGitHubReader and git
only pushes to a local bare repository in the test's temporary folder. Nothing ever reaches GitHub. Secrets are
built at run time (a test RSA key, token-shaped strings from parts), so the repository holds no secret-like literal.
"""

from __future__ import annotations

import base64
import json
import logging
import shutil
import threading
from contextlib import closing
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from urllib.parse import unquote

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app import create_app
from app.adapters.github_app import GitHubAppWriter, app_jwt, ensure_allowed_request
from app.adapters.github_rest import GitHubRestReader
from app.config import PROJECT_ROOT
from app.domain.errors import GitHubError, PolicyViolation, WriteNotAllowed
from app.domain.states import KIND_DEVELOPMENT, KIND_PULL_REQUEST, RunState
from app.logging_setup import redact
from app.schemas.analysis import AnalysisProposal
from app.schemas.development import ChangedFile, CheckResult, DevelopmentRecord
from app.schemas.promotion import CompareResult
from app.schemas.pull_request import AppInstallation, CheckRun, PullRequestInfo
from app.services.development.git import GitClient, ensure_allowed_git
from app.services.development.images import ImageDownloader
from app.services.development.process import ProcessResult
from app.services.development.workspace import WORKSPACE_IN_USE_MESSAGE, WorkspaceInUse, WorkspaceManager
from app.services.pull_request.content import (FINAL_LINE, MAX_BODY_CHARS, PullRequestInputs, agent_assumptions,
                                               build_content, commit_message, commit_subject, find_closing_keywords,
                                               issue_acceptance_criteria)
from app.services.pull_request.readiness import evaluate_installation, key_path_problem
from app.services.pull_request.service import push_environment
from tests.conftest import FakeCall, FakeProcessRunner, make_issue, set_csrf
from tests.test_development import (HybridRunner, agent_writes, analyze, development_runs, git, only_reads,  # noqa: F401
                                    origin, run_development, send_feedback, svc)
from tests.test_ui_language import assert_english, visible_text

CLIENT_ID = "Iv23liTESTCLIENT01"
OWNER_TEST_TOKEN = "owner-test-token"
# Token-shaped values built from parts (never a literal in the repository). Installation tokens may be long.
TOKEN = "gh" + "s_" + "T" * 90
PEM_HEADER = "-----" + "BEGIN PRIVATE KEY" + "-----"
CONTENT = {"lib/main.dart": "void main() {\n  print('roulette');\n}\n", "test/main_test.dart": "// new test\n"}


# ---------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def key_file(tmp_path, rsa_key) -> Path:
    folder = tmp_path / "secrets"
    folder.mkdir()
    path = folder / "factory-bot.pem"
    path.write_bytes(rsa_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return path


class FakeGitHubApi:
    """App endpoints and bot lookup, with GitHub's separation of App JWTs from other credentials."""

    def __init__(self, *, bare: Path | None = None, permissions: dict | None = None, selection: str = "selected",
                 installed: bool = True) -> None:
        self.bare = bare
        self.permissions = permissions or {"contents": "write", "pull_requests": "write", "metadata": "read"}
        self.selection = selection
        self.installed = installed
        self.pull_status = 201
        self.installation_token = TOKEN
        self.failures: dict[str, int] = {}
        self.requests: list[tuple[str, str, dict, object]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, path, dict(request.headers), body))
        jwt_endpoint = (request.method, path) in {
            ("GET", "/app"), ("GET", "/repos/octo/demo/installation"),
            ("POST", "/app/installations/77/access_tokens"),
        }
        authorization = request.headers.get("authorization", "")
        is_jwt = authorization.startswith("Bearer eyJ") and authorization != f"Bearer {self.installation_token}"
        if is_jwt != jwt_endpoint:
            return httpx.Response(401, json={"message": "Wrong credential for endpoint"})
        if (request.method, path) == ("POST", "/repos/octo/demo/pulls"):
            if authorization != f"Bearer {self.installation_token}":
                return httpx.Response(401, json={"message": "Expected the minted installation credential"})
        if path in self.failures:
            return httpx.Response(self.failures[path], json={"message": "Response body should not appear in readiness"})
        if (request.method, path) == ("GET", "/app"):
            return httpx.Response(200, json={"id": 9, "slug": "factory-bot"})
        if (request.method, path) == ("GET", "/repos/octo/demo/installation"):
            if not self.installed:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"id": 77, "permissions": self.permissions,
                                             "repository_selection": self.selection})
        if (request.method, path) == ("GET", "/users/factory-bot[bot]"):
            return httpx.Response(200, json={"id": 4242, "login": "factory-bot[bot]", "type": "Bot"})
        if (request.method, path) == ("POST", "/app/installations/77/access_tokens"):
            return httpx.Response(201, json={"token": self.installation_token, "expires_at": "2026-12-28T13:00:00Z"})
        if (request.method, path) == ("POST", "/repos/octo/demo/pulls"):
            if self.pull_status != 201:
                return httpx.Response(self.pull_status, json={"message": "Validation Failed", "errors": [
                    {"message": f"A pull request already exists for octo:{body['head']}."}]})
            sha = bare_git(self.bare, "rev-parse", f"refs/heads/{body['head']}") if self.bare else "c" * 40
            return httpx.Response(201, json={"number": 101, "html_url": "https://github.com/octo/demo/pull/101",
                                             "state": "open", "head": {"ref": body["head"], "sha": sha},
                                             "base": {"ref": body["base"]}, "user": {"login": "factory-bot[bot]"}})
        return httpx.Response(404, json={"message": "Not Found"})

    def calls(self, method: str | None = None) -> list[tuple[str, str]]:
        return [(m, p) for m, p, _, _ in self.requests if method is None or m == method]


class RecordingRunner(HybridRunner):
    """Real git (local repositories only), recorded like the fake runner records its calls."""

    def run(self, args, **kwargs):
        if Path(args[0]).stem.lower() == "git":
            self.calls.append(FakeCall(list(args), Path(kwargs["cwd"]), dict(kwargs["env"]), kwargs["timeout_s"],
                                       kwargs.get("stdin_text"), kwargs.get("stdout_path"), kwargs.get("stderr_path")))
        return super().run(args, **kwargs)


def read_bot_user(api, slug: str, *, token: str | None = None) -> int:
    with closing(GitHubRestReader(token=token, transport=httpx.MockTransport(api))) as reader:
        return reader.get_bot_user_id(slug)


def project_branches(repository: str) -> tuple[str, str] | None:
    """The test registry's branches (octo/demo: dev → main), as the container wires them from the database."""
    return {"octo/demo": ("dev", "main"), "octo/second": ("develop", "main")}.get(repository.lower())


def make_writer(key: Path | None, api, *, owner_token: str | None = None, **kwargs) -> GitHubAppWriter:
    return GitHubAppWriter(client_id=CLIENT_ID, private_key_path=key, transport=httpx.MockTransport(api),
                           get_bot_user_id=partial(read_bot_user, api, token=owner_token),
                           project_branches=kwargs.pop("project_branches", project_branches), **kwargs)


@pytest.fixture
def github_api(origin) -> FakeGitHubApi:
    return FakeGitHubApi(bare=origin)


@pytest.fixture
def pr_app(settings, fake_github, fake_llm, origin, key_file, github_api):
    configured = settings.with_overrides(github_app_client_id=CLIENT_ID, github_app_private_key_path=key_file)
    runner = RecordingRunner()
    application = create_app(configured, github_reader=fake_github, llm_provider=fake_llm, process_runner=runner,
                             clone_url=lambda repository: str(origin), github_writer=make_writer(key_file, github_api))
    application.config["runner"] = runner
    yield application
    application.extensions["factory"].close()


def succeeded_run(client, app, fake_github):
    ref, run, record = run_development(client, app, fake_github, agent=agent_writes(CONTENT))
    assert run.state == RunState.SUCCEEDED, (run.error_code, run.error_message)
    return ref, run, record


def open_pr(client, run_id: int, diff_sha256: str, **fields: str) -> str:
    return client.post(f"/executions/{run_id}/pull-request", data={"csrf_token": set_csrf(client),
                                                                   "diff_sha256": diff_sha256, **fields},
                       follow_redirects=True).get_data(as_text=True)


def preview(client, run_id: int) -> str:
    return client.get(f"/executions/{run_id}/pull-request", follow_redirects=True).get_data(as_text=True)


def bare_git(bare: Path, *args: str) -> str:
    """git in the bare origin, addressed explicitly (safe.bareRepository=explicit may be set globally)."""
    return git(f"--git-dir={bare}", *args, cwd=bare.parent)


def refs(bare: Path) -> set[str]:
    return set(bare_git(bare, "for-each-ref", "--format=%(refname)").splitlines())


def pushes(app) -> list[FakeCall]:
    return [call for call in app.config["runner"].calls if "push" in call.args]


# ---------------------------------------------------------------- the App writer: JWT, discovery, allowlist


def test_app_jwt_is_rs256_with_the_client_id_and_a_short_lifetime(key_file, rsa_key):
    token = app_jwt(CLIENT_ID, key_file, now=1_800_000_000)
    assert jwt.get_unverified_header(token)["alg"] == "RS256"
    claims = jwt.decode(token, rsa_key.public_key(), algorithms=["RS256"], options={"verify_exp": False,
                                                                                  "verify_iat": False})
    assert claims == {"iss": CLIENT_ID, "iat": 1_800_000_000 - 60, "exp": 1_800_000_000 + 540}
    assert claims["exp"] - claims["iat"] <= 600
    assert redact(f"Bearer {token}") == "[REDACTED]" and token not in redact(f"jwt={token}")


def test_a_broken_key_never_leaks_into_the_error(tmp_path):
    bad = tmp_path / "bad.pem"
    bad.write_text(PEM_HEADER + "\nnot-a-key-secretvalue\n", encoding="utf-8")
    with pytest.raises(GitHubError) as caught:
        app_jwt(CLIENT_ID, bad)
    assert "secretvalue" not in caught.value.message and "secretvalue" not in (caught.value.detail or "")
    assert caught.value.code == "PULL_REQUEST_NOT_READY"


@pytest.mark.parametrize("owner_token,dotted_token", [(None, False), (OWNER_TEST_TOKEN, False),
                                                     (None, True)], ids=["anonymous", "owner-token", "dotted-token"])
def test_the_app_jwt_is_sent_only_to_app_endpoints(key_file, rsa_key, owner_token, dotted_token):
    api = FakeGitHubApi(permissions={"contents": "write", "pull_requests": "write", "metadata": "read"})
    if dotted_token:
        api.installation_token = ".".join(("eyJopaque", "mock", "value"))
    with closing(make_writer(key_file, api, owner_token=owner_token)) as writer:
        installation = writer.discover("octo/demo")
        token = writer.mint_token(installation, "octo/demo")
        writer.create_pull_request("octo/demo", token, head="factory/issue-84-abcdef12", base="dev", title="t", body="b")
    assert (installation.slug, installation.installation_id, installation.bot_user_id) == ("factory-bot", 77, 4242)
    assert installation.bot_login == "factory-bot[bot]"
    assert installation.bot_email == "4242+factory-bot[bot]@users.noreply.github.com"  # the bot user ID, not the App ID
    assert installation.repository_selection == "selected"
    assert api.calls() == [("GET", "/app"), ("GET", "/repos/octo/demo/installation"),
                           ("GET", "/users/factory-bot[bot]"), ("POST", "/app/installations/77/access_tokens"),
                           ("POST", "/repos/octo/demo/pulls")]
    for index, (_, _, headers, _) in enumerate(api.requests):
        assert headers["accept"] == "application/vnd.github+json" and headers["x-github-api-version"] == "2022-11-28"
        authorization = headers.get("authorization")
        if index in (0, 1, 3):
            assert authorization is not None
            claims = jwt.decode(authorization.removeprefix("Bearer "), rsa_key.public_key(), algorithms=["RS256"])
            assert claims["iss"] == CLIENT_ID
        elif index == 2:
            assert authorization == (f"Bearer {owner_token}" if owner_token else None)
        else:
            assert authorization == f"Bearer {api.installation_token}"


def test_fake_github_rejects_an_app_jwt_for_a_bot_lookup(key_file):
    with httpx.Client(transport=httpx.MockTransport(FakeGitHubApi()), base_url="https://api.github.com") as client:
        response = client.get("/users/factory-bot%5Bbot%5D",
                              headers={"Authorization": f"Bearer {app_jwt(CLIENT_ID, key_file)}"})
    assert response.status_code == 401


def test_tokens_are_minted_for_one_repository_and_never_length_checked(key_file):
    api = FakeGitHubApi()
    writer = make_writer(key_file, api)
    installation = writer.discover("octo/demo")
    token = writer.mint_token(installation, "octo/demo")
    assert token.value == TOKEN and TOKEN not in repr(token)
    method, path, _, body = api.requests[-1]
    assert (method, path) == ("POST", "/app/installations/77/access_tokens")
    assert body == {"repositories": ["demo"], "permissions": {"contents": "write", "pull_requests": "write"}}
    info = writer.create_pull_request("octo/demo", token, head="factory/issue-84-abcdef12",
                                      base="dev", title="T (#84)", body="Refs #84")
    method, path, headers, body = api.requests[-1]
    assert (method, path, headers["authorization"]) == ("POST", "/repos/octo/demo/pulls", f"Bearer {TOKEN}")
    assert body == {"title": "T (#84)", "head": "factory/issue-84-abcdef12", "base": "dev", "body": "Refs #84",
                    "draft": False}
    assert (info.number, info.state) == (101, "open")


@pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"])
@pytest.mark.parametrize("app_jwt_auth", [True, False], ids=["app-jwt", "installation-token"])
@pytest.mark.parametrize("path,allowed", [
    ("/app", ("GET", True)),
    ("/repos/octo/demo/installation", ("GET", True)),
    ("/app/installations/77/access_tokens", ("POST", True)),
    ("/repos/octo/demo/pulls", ("POST", False)),
    ("/repos/octo/other/installation", None),
    ("/repos/octo/other/pulls", None),
    ("/repos/octo/demo/pulls/", None),
    ("/repos/octo/demo/pulls?draft=false", None),
    ("/repos/octo/demo/%70ulls", None),
    ("/repos/octo/demo/pulls/1/merge", None),
    ("/repos/octo/demo/pulls/1/reviews", None),
    ("/repos/octo/demo/issues/1/comments", None),
    ("/repos/octo/demo/issues/1/labels", None),
    ("/repos/octo/demo/git/refs", None),
    ("/repos/octo/demo/contents/README.md", None),
    ("/repos/octo/demo/commits/abcdef1/check-runs", None),
    ("/app/installations/0/access_tokens", None),
    ("/app/installations/77/access_tokens/extra", None),
    ("/users/factory-bot[bot]", None),
    ("/graphql", None),
])
def test_the_writer_allowlist_is_credential_and_repository_scoped(method, path, app_jwt_auth, allowed):
    if (method, app_jwt_auth) == allowed:
        ensure_allowed_request(method, path, repository="octo/demo", app_jwt_auth=app_jwt_auth)
    else:
        with pytest.raises(WriteNotAllowed):
            ensure_allowed_request(method, path, repository="octo/demo", app_jwt_auth=app_jwt_auth)


def test_the_writer_blocks_requests_before_they_are_sent(key_file):
    api = FakeGitHubApi()
    writer = make_writer(key_file, api)
    for method, path in (("PUT", "/repos/octo/demo/pulls/1/merge"), ("POST", "/repos/octo/demo/issues/1/comments")):
        with pytest.raises(WriteNotAllowed):
            writer._client.request(method, path)
    assert api.requests == []


def test_the_writer_blocks_an_app_jwt_on_the_pull_request_endpoint(key_file):
    api = FakeGitHubApi()
    with closing(make_writer(key_file, api)) as writer, pytest.raises(WriteNotAllowed):
        writer.create_pull_request("octo/demo", app_jwt(CLIENT_ID, key_file), head="factory/issue-84-abcdef12",
                                   base="dev", title="t", body="b")
    assert api.requests == []


def test_the_writer_blocks_an_installation_token_for_a_different_repository(key_file):
    api = FakeGitHubApi()
    with closing(make_writer(key_file, api)) as writer:
        token = writer.mint_token(writer.discover("octo/demo"), "octo/demo")
        before = api.calls()
        with pytest.raises(WriteNotAllowed):
            writer.create_pull_request("octo/other", token, head="factory/issue-84-abcdef12",
                                       base="dev", title="t", body="b")
    assert api.calls() == before


def test_the_request_hook_blocks_a_scoped_installation_token_on_an_app_endpoint(key_file):
    api = FakeGitHubApi()
    with closing(make_writer(key_file, api)) as writer:
        token = writer.mint_token(writer.discover("octo/demo"), "octo/demo")
        before = api.calls()

        def change_endpoint(request: httpx.Request) -> None:
            request.url = request.url.copy_with(path="/app/installations/77/access_tokens")

        writer._client.event_hooks["request"].insert(0, change_endpoint)
        with pytest.raises(WriteNotAllowed, match="not on the pull request allowlist"):
            writer.create_pull_request("octo/demo", token, head="factory/issue-84-abcdef12",
                                       base="dev", title="t", body="b")
    assert api.calls() == before


def test_redaction_removes_tokens_headers_and_key_content():
    basic = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    text = (f"push failed: {TOKEN} / AUTHORIZATION: basic {basic} / Authorization: Bearer abc.def / "
            f"{PEM_HEADER}\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----")
    cleaned = redact(text)
    assert TOKEN not in cleaned and basic not in cleaned and "abc.def" not in cleaned and "MIIEvQ" not in cleaned
    assert "ghs_" not in redact("short ghs_x token")
    failure = GitClient.describe_failure(["push"], ProcessResult(exit_code=128, duration_ms=1,
                                                                 stderr=f"fatal: auth {TOKEN} rejected"))
    assert TOKEN not in failure and "[REDACTED]" in failure


def test_a_rejected_pull_request_error_is_redacted(key_file):
    api = FakeGitHubApi()
    api.pull_status = 422
    with closing(make_writer(key_file, api)) as writer:
        token = writer.mint_token(writer.discover("octo/demo"), "octo/demo")
        with pytest.raises(GitHubError) as caught:
            writer.create_pull_request("octo/demo", token, head="factory/issue-1-abcdef12",
                                       base="dev", title="t", body="b")
    assert caught.value.status_code == 422 and "already exists" in caught.value.message
    assert TOKEN not in caught.value.message and TOKEN not in (caught.value.detail or "")


# ---------------------------------------------------------------- git: the guarded push, commit and apply

PUSH_URL = "https://github.com/octo/demo.git"
REFSPEC = "HEAD:refs/heads/factory/issue-94-d30b734c"


@pytest.mark.parametrize("args", [
    ["-C", "wt", "push", "--no-verify", PUSH_URL, REFSPEC],
    ["-C", "wt", "-c", "commit.gpgsign=false", "commit", "--no-verify", "-F", r"C:\runs\r9\commit-message.txt"],
    ["-C", "wt", "apply", "--check", r"C:\runs\r9\diff.patch"],
    ["-C", "wt", "apply", "--index", r"C:\runs\r9\diff.patch"],
    ["-C", "repo", "worktree", "prune"],
])
def test_git_guard_allows_the_pull_request_commands(args):
    ensure_allowed_git(args)


@pytest.mark.parametrize("args", [
    ["push", "--no-verify", PUSH_URL, "HEAD:refs/heads/dev"],
    ["push", "--no-verify", PUSH_URL, "HEAD:refs/heads/main"],
    ["push", "--no-verify", PUSH_URL, "HEAD:dev"],
    ["push", "--no-verify", PUSH_URL, "HEAD:refs/tags/v1"],
    ["push", "--no-verify", PUSH_URL, "+" + REFSPEC],
    ["push", "--no-verify", PUSH_URL, "HEAD:refs/heads/feature/x"],
    ["push", "--no-verify", PUSH_URL, "HEAD:refs/heads/factory/issue-94-D30B734C"],
    ["push", "--no-verify", PUSH_URL, "main:refs/heads/factory/issue-94-d30b734c"],
    ["push", "--force", PUSH_URL, REFSPEC], ["push", "-f", PUSH_URL, REFSPEC],
    ["push", "--no-verify", "--force", PUSH_URL, REFSPEC], ["push", "--no-verify", PUSH_URL, REFSPEC, "--force"],
    ["push", "--no-verify", "--force-with-lease", PUSH_URL, REFSPEC], ["push", PUSH_URL, REFSPEC],
    ["push", "--no-verify", "--all", PUSH_URL], ["push", "--no-verify", "--tags", PUSH_URL],
    ["push", "--no-verify", "--mirror", PUSH_URL], ["push", "--no-verify", "--delete", PUSH_URL, REFSPEC],
    ["push", "--no-verify", "origin", REFSPEC],
    ["push", "--no-verify", "https://x-access-token:secret@github.com/octo/demo.git", REFSPEC],
    ["push", "--no-verify", "https://evil.example.com/octo/demo.git", REFSPEC],
    ["push", "--no-verify", r"\\server\share\repo.git", REFSPEC],
    ["-c", "credential.helper=store", "push", "--no-verify", PUSH_URL, REFSPEC],
    ["push", "--receive-pack=evil", PUSH_URL, REFSPEC],
    ["commit", "-m", "x"], ["commit", "--no-verify", "-F", "-"], ["commit", "--amend", "--no-verify", "-F", "m.txt"],
    ["commit", "--no-verify", "-F", "m.txt", "--allow-empty"],
    ["apply", "patch.diff"], ["apply", "--unsafe-paths", "patch.diff"], ["apply", "--index", "--directory=x", "p"],
    ["apply", "--3way", "p.diff"], ["tag", "v1"], ["merge", "dev"], ["rebase", "dev"], ["reset", "--hard"],
])
def test_git_guard_rejects_other_refs_force_and_other_commits(args):
    with pytest.raises(PolicyViolation):
        ensure_allowed_git(args)


def test_push_argv_never_contains_the_token_and_the_environment_carries_it(tmp_path):
    runner = FakeProcessRunner()
    env = push_environment(TOKEN, tmp_path / "no-hooks")
    GitClient(runner).run(["-C", str(tmp_path), "push", "--no-verify", PUSH_URL, REFSPEC], cwd=tmp_path, env=env)
    call = runner.calls[0]
    assert not any(TOKEN in arg or "x-access-token" in arg for arg in call.args)
    basic = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert call.env["GIT_CONFIG_COUNT"] == "3"
    assert (call.env["GIT_CONFIG_KEY_0"], call.env["GIT_CONFIG_VALUE_0"]) == (
        "http.https://github.com/.extraheader", f"AUTHORIZATION: basic {basic}")
    assert (call.env["GIT_CONFIG_KEY_1"], call.env["GIT_CONFIG_VALUE_1"]) == ("credential.helper", "")
    assert call.env["GIT_CONFIG_KEY_2"] == "core.hooksPath"
    assert (call.env["GIT_TERMINAL_PROMPT"], call.env["GCM_INTERACTIVE"]) == ("0", "never")
    assert not any("TOKEN" in name.upper() for name in call.env)
    with pytest.raises(ValueError):  # only git variables can be added
        GitClient(runner).run(["status"], cwd=tmp_path, env={"GITHUB_TOKEN": "x"})


# ---------------------------------------------------------------- pull request content


def make_record(**overrides) -> DevelopmentRecord:
    now = datetime(2026, 12, 28, tzinfo=timezone.utc)
    data = {"run_id": 9, "proposal_id": "p1", "approval_hash": "d30b734c1b26", "base_branch": "dev",
            "base_sha": "f1f1021dd3de" + "0" * 28, "branch": "factory/issue-94-d30b734c", "run_dir": "C:/w/runs/r9",
            "diff_sha256": "e" * 64, "lines_added": 35, "lines_removed": 23, "created_at": now, "updated_at": now,
            "changed_files": [ChangedFile(path="lib/top_bar.dart", status="M", added=30, removed=23),
                              ChangedFile(path="test/top_bar_test.dart", status="A", added=5, removed=0)],
            "checks": [CheckResult(name="flutter test", command=["flutter", "test"], status="passed",
                                   duration_ms=64_000, log="checks/test.log")]}
    data.update(overrides)
    return DevelopmentRecord.model_validate(data)


def make_proposal(**overrides) -> AnalysisProposal:
    now = datetime(2026, 12, 28, tzinfo=timezone.utc)
    data = {"proposal_id": "p1", "repository": "yesithv/demo", "issue_number": 94, "issue_title": "Top bar",
            "issue_url": "https://github.com/yesithv/demo/issues/94", "issue_body_hash": "h", "issue_updated_at": now,
            "provider": "ollama", "model": "llama3.2", "prompt_version": "issue-analysis/v1.1", "created_at": now,
            "duration_ms": 1, "attempts": 1, "classification": "bug",
            "summary": "Make the wallet, gem counter and roulette as tall as the Store tile. Fixes #12, cc @octocat.",
            "observed_facts": [], "constraints": [], "missing_information": [],
            "suggested_acceptance_criteria": ["All four top-bar elements have the same rendered height.",
                                              "Closes #13 <script>alert(1)</script>"],
            "questions": [], "assumptions": [], "duplicate_candidates": [], "resolved_candidates": [],
            "discarded_references": [], "confidence": "medium", "confidence_note": "", "recommendation":
                "ready_for_human_review", "recommendation_rationale": ""}
    data.update(overrides)
    return AnalysisProposal.model_validate(data)


def inputs(**overrides) -> PullRequestInputs:
    data = {"issue_number": 94, "issue_title": "Top bar elements must match the Store tile height",
            "issue_body": "The icons are too small.\n\n## Acceptance criteria\n- [ ] Wallet is as tall as Store\n"
                          "- Gem counter too (fixes #5)\n\n## Notes\n- not a criterion\n",
            "proposal": make_proposal(), "record": make_record(), "run_id": 9,
            "agent_summary": "Changed lib/top_bar.dart.\n\n## Assumptions\n- The Store tile is the reference.\n"
                             "- Resolves #7 by the way, see @someone ```break```\n\n## Checks\nAll passed.",
            "approval_comment_url": "https://github.com/yesithv/demo/issues/94#issuecomment-1",
            "verified_at": datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc), "issue_cost_text": "18.7 AI credits",
            "issue_runs": 1}
    data.update(overrides)
    return PullRequestInputs(**data)


def test_pull_request_body_has_every_section_and_no_closing_keyword():
    content = build_content(inputs())
    body = content.body
    assert content.title == "Top bar elements must match the Store tile height (#94)"
    for expected in ("## Summary", "## Acceptance criteria", "From the approved proposal:", "From Issue #94:",
                     "Wallet is as tall as Store", "## Changed files", "`lib/top_bar.dart` — Modified (+30 −23)",
                     "`test/top_bar_test.dart` — Added (+5 −0)", "## Checks run by the Factory",
                     "`flutter test` — Passed (1 min 4 s)", "## Agent assumptions", "The Store tile is the reference.",
                     "## Approval", "`d30b734c1b26`", "#issuecomment-1", "2026-12-28 12:00 UTC", "## Cost",
                     "Coding agent, Issue #94: 18.7 AI credits (1 development run)", "## Provenance", "Factory run: #9",
                     f"`{'e' * 64}`", "Refs #94"):
        assert expected in body, expected
    assert body.rstrip().endswith(FINAL_LINE)
    assert "not a criterion" not in body and "## Checks\nAll passed." not in body
    assert find_closing_keywords(body) == [] and find_closing_keywords(content.commit_message) == []
    assert "<script>" not in body and "&lt;script&gt;" in body  # untrusted text is escaped
    assert "@octocat" not in body and "@someone" not in body  # no mentions
    assert "````text" in body  # the fence is longer than the backticks in the agent's text


def test_pull_request_body_is_truncated_but_keeps_the_footer():
    files = [ChangedFile(path=f"lib/generated/file_{index:05d}_{'x' * 40}.dart", added=1, removed=0)
             for index in range(2000)]
    content = build_content(inputs(record=make_record(changed_files=files),
                                   agent_summary="Assumptions:\n" + "y" * 5000))
    assert content.truncated and len(content.body) <= MAX_BODY_CHARS
    assert "Refs #94" in content.body and content.body.rstrip().endswith(FINAL_LINE)
    assert "truncated to 60,000 characters" in content.body
    short = build_content(inputs(agent_summary="Assumptions:\n" + "y" * 5000))
    assert "… (truncated)" in short.body and "y" * 2001 not in short.body


def test_commit_message_has_no_bom_no_closing_keywords_and_a_short_subject():
    message = commit_message("Fix #12: the roulette icon is smaller than the shop icon in the top bar of the game",
                             94, approval_hash="d30b734c1b26", run_id=9, diff_sha256="e" * 64)
    subject, _, body = message.partition("\n\n")
    assert len(subject) <= 72 and subject.endswith(" (#94)") and "issue 12" in subject
    assert body.splitlines() == ["Refs #94", "Approved proposal: d30b734c1b26", "Factory run: #9",
                                 f"Diff SHA-256: {'e' * 64}"]
    assert not message.encode("utf-8").startswith(b"\xef\xbb\xbf")
    assert find_closing_keywords(message) == []
    for text in ("Fixes #12", "closes: #3", "Resolved octo/demo#4", "fix https://github.com/o/r/issues/5"):
        assert find_closing_keywords(text), text
    assert find_closing_keywords("Refs #94 and fixed the icons") == []
    assert commit_subject("Short", 94) == "Short (#94)"


def test_acceptance_criteria_and_assumptions_are_extracted():
    body = "Intro\n**Acceptance criteria**\n1. One\n2) Two\n* Three\n### Next\n- no"
    assert issue_acceptance_criteria(body) == ["One", "Two", "Three"]
    assert issue_acceptance_criteria("No criteria here.") == []
    assert agent_assumptions("Done.\n**Assumptions:** the shop icon is the reference.") == (
        "the shop icon is the reference.", True)
    assert agent_assumptions("Done without notes.") == ("Done without notes.", False)


# ---------------------------------------------------------------- readiness


def installation(**overrides) -> AppInstallation:
    data = {"slug": "factory-bot", "bot_user_id": 4242, "installation_id": 77, "repository_selection": "selected",
            "permissions": {"contents": "write", "pull_requests": "write", "metadata": "read"}}
    data.update(overrides)
    return AppInstallation(**data)


def levels(items) -> dict[str, str]:
    return {item.name: item.level for item in items}


def test_readiness_fails_without_write_permissions_and_warns_on_extras():
    assert set(levels(evaluate_installation(installation(), "octo/demo")).values()) == {"ok"}
    failing = evaluate_installation(installation(permissions={"contents": "read", "metadata": "read"}), "octo/demo")
    assert levels(failing)["Contents permission"] == "fail" and levels(failing)["Pull requests permission"] == "fail"
    assert "Read-only" in next(item.text for item in failing if item.name == "Contents permission")
    warned = evaluate_installation(installation(repository_selection="all", permissions={
        "contents": "write", "pull_requests": "write", "metadata": "read", "issues": "write"}), "octo/demo")
    assert levels(warned)["Repository access"] == "warn" and levels(warned)["Extra permissions"] == "warn"
    assert "issues (write)" in next(item.text for item in warned if item.name == "Extra permissions")
    assert "fail" not in levels(warned).values()


def test_the_key_file_must_exist_outside_the_repository_and_the_workspaces(tmp_path, key_file):
    workspaces = tmp_path / "workspaces"
    assert key_path_problem(key_file, factory_root=PROJECT_ROOT, workspaces_dir=workspaces) is None
    assert "not set" in key_path_problem(None, factory_root=PROJECT_ROOT, workspaces_dir=workspaces)
    assert "No private key file" in key_path_problem(tmp_path / "missing.pem", factory_root=PROJECT_ROOT,
                                                     workspaces_dir=workspaces)
    assert "outside the Factory repository" in key_path_problem(
        PROJECT_ROOT / "README.md", factory_root=PROJECT_ROOT, workspaces_dir=workspaces)
    inside = workspaces / "bot.pem"
    inside.parent.mkdir()
    inside.write_text("x", encoding="utf-8")
    assert "FACTORY_WORKSPACES_DIR" in key_path_problem(inside, factory_root=PROJECT_ROOT, workspaces_dir=workspaces)


def test_settings_readiness_without_configuration(client):
    html = assert_english(client, "/settings/check-pull-requests", method="post", data={"csrf_token": set_csrf(client)})
    assert "Not ready to open pull requests. FACTORY_GITHUB_APP_CLIENT_ID is not set." in html
    assert "Pull request readiness" in visible_text(html)


def test_settings_readiness_shows_the_bot_and_warnings_but_never_the_key(settings, fake_github, fake_llm,
                                                                         fake_processes, key_file):
    api = FakeGitHubApi(selection="all", permissions={"contents": "write", "pull_requests": "write",
                                                      "metadata": "read", "issues": "write"})
    configured = settings.with_overrides(github_app_client_id=CLIENT_ID, github_app_private_key_path=key_file)
    application = create_app(configured, github_reader=fake_github, llm_provider=fake_llm,
                             process_runner=fake_processes, github_writer=make_writer(key_file, api))
    try:
        client = application.test_client()
        assert "Not checked yet" in visible_text(client.get("/settings/").get_data(as_text=True))
        assert api.requests == []  # never checked on page load
        html = assert_english(client, "/settings/check-pull-requests", method="post",
                              data={"csrf_token": set_csrf(client)})
        text = visible_text(html)
        assert "Ready to open pull requests as factory-bot[bot], with 2 warnings." in text
        assert "Ready with warnings" in text and str(key_file) in text and "issues (write)" in text
        assert "BEGIN" not in html and {method for method, _ in api.calls()} == {"GET"}
        api.installed = False
        html = client.post("/settings/check-pull-requests", data={"csrf_token": set_csrf(client)},
                           follow_redirects=True).get_data(as_text=True)
        assert "Not ready to open pull requests. GitHub could not find the App installation" in html
    finally:
        application.extensions["factory"].close()


@pytest.mark.parametrize("path,status,error_code", [
    ("/app", 401, "GITHUB_APP_AUTH_FAILED"),
    ("/repos/octo/demo/installation", 403, "GITHUB_FORBIDDEN"),
    ("/users/factory-bot[bot]", 401, "GITHUB_AUTH_REQUIRED"),
])
def test_settings_readiness_reports_the_failed_endpoint_and_status(settings, fake_github, fake_llm, fake_processes,
                                                                  key_file, path, status, error_code, caplog,
                                                                  monkeypatch):
    api = FakeGitHubApi()
    api.failures[path] = status
    configured = settings.with_overrides(github_app_client_id=CLIENT_ID, github_app_private_key_path=key_file)
    monkeypatch.setattr(fake_github, "get_bot_user_id", partial(read_bot_user, api, token=OWNER_TEST_TOKEN))
    monkeypatch.setattr("app.container.GitHubAppWriter", partial(GitHubAppWriter, transport=httpx.MockTransport(api)))
    application = create_app(configured, github_reader=fake_github, llm_provider=fake_llm, process_runner=fake_processes)
    try:
        monkeypatch.setattr(logging.getLogger("factory"), "propagate", True)
        client = application.test_client()
        html = client.post("/settings/check-pull-requests", data={"csrf_token": set_csrf(client)},
                           follow_redirects=True).get_data(as_text=True)
        endpoint = f"GET {path}, HTTP {status}"
        assert "Not ready to open pull requests" in visible_text(html)
        assert endpoint in visible_text(html)
        assert any(endpoint in record.getMessage() and getattr(record, "error_code", None) == error_code
                   for record in caplog.records)
        for output in (html, caplog.text):
            assert OWNER_TEST_TOKEN not in output and "Bearer" not in output
            assert "Response body should not appear in readiness" not in output
        assert not api.calls("POST")
    finally:
        application.extensions["factory"].close()


# ---------------------------------------------------------------- Slice 8 demo fixes


def test_discard_reports_windows_folder_locks_without_mentioning_the_internet(tmp_path):
    runner = FakeProcessRunner()
    manager = WorkspaceManager(tmp_path / "ws", GitClient(runner))
    clone = manager.clone_dir("octo/demo")
    (clone / ".git").mkdir(parents=True)
    worktree = manager.worktree_dir("octo/demo", 94, 9)
    worktree.mkdir(parents=True)
    (worktree / ".git").write_text("gitdir: x", encoding="utf-8")

    def handler(call):
        if "--show-toplevel" in call.args:
            return 0, str(worktree)
        if "remove" in call.args:
            return ProcessResult(exit_code=255, duration_ms=1,
                                 stderr=f"error: failed to delete '{worktree}': Invalid argument")
        return 0, ""

    runner.handlers["git"] = handler
    with pytest.raises(WorkspaceInUse) as caught:
        manager.discard("octo/demo", worktree, "factory/issue-94-d30b734c")
    assert caught.value.message == WORKSPACE_IN_USE_MESSAGE and caught.value.code == "WORKSPACE_IN_USE"
    assert "internet" not in caught.value.message.lower() and "internet" not in caught.value.info.guidance.lower()
    assert "a terminal running flutter run" in caught.value.message

    (worktree / ".git").unlink()  # the interrupted removal left a folder that is no longer a worktree
    runner.calls.clear()
    assert manager.discard("octo/demo", worktree, "factory/issue-94-d30b734c") == "pruned"
    assert ["-C", str(clone), "worktree", "prune"] == runner.calls[0].args[1:] and not worktree.exists()


def test_the_image_warning_names_only_the_redirect_host(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://evil.example.com/img.png?token=signed-secret"})

    downloader = ImageDownloader(transport=httpx.MockTransport(handler))
    result = downloader.download(["https://github.com/user-attachments/assets/abc"], tmp_path)
    downloader.close()
    assert result.warnings == ["Image 1 not attached: it redirects to a host that is not allowed "
                               "(evil.example.com)."]


# ---------------------------------------------------------------- end to end: real git, local bare origin


@pytest.mark.local_processes("git")
def test_open_pull_request_end_to_end(pr_app, fake_github, github_api, origin, settings):
    client = pr_app.test_client()
    services = svc(pr_app)
    ref, run, record = succeeded_run(client, pr_app, fake_github)
    branch = f"factory/issue-84-{ref.approval_hash[:8]}"
    worktree = Path(record.worktree_path)
    before = refs(origin)

    page = client.get(f"/executions/{run.id}").get_data(as_text=True)
    assert f'href="/executions/{run.id}/pull-request"' in page and "Coming later" not in page
    assert ("When you finish, press <kbd>q</kbd> in that terminal and close it before Discard workspace."
            in page)

    html = client.get(f"/executions/{run.id}/pull-request").get_data(as_text=True)
    text = visible_text(html)
    for expected in (f"Push branch\n{branch}", "Open a pull request to\ndev", "factory-bot[bot]",
                     "4242+factory-bot[bot]@users.noreply.github.com", "Replace lateral obstacles with jump obstacles "
                     "(#84)", "Refs #84", FINAL_LINE, "Push branch and open pull request", "Cancel",
                     "lib/main.dart", "test/main_test.dart"):
        assert expected in text, expected
    assert_english(client, f"/executions/{run.id}/pull-request")
    assert github_api.calls("POST") == [] and pushes(pr_app) == [] and refs(origin) == before
    assert worktree.is_dir()  # the preview changes nothing

    html = open_pr(client, run.id, record.diff_sha256)
    assert f"Pull request #101 opened to dev from {branch} by factory-bot[bot]." in html
    assert refs(origin) - before == {f"refs/heads/{branch}"} and before <= refs(origin)  # exactly one new ref
    author = bare_git(origin, "log", "-1", "--format=%an|%ae|%cn|%ce|%P", branch).split("|")
    assert author == ["factory-bot[bot]", "4242+factory-bot[bot]@users.noreply.github.com", "factory-bot[bot]",
                      "4242+factory-bot[bot]@users.noreply.github.com", record.base_sha]
    message = bare_git(origin, "log", "-1", "--format=%B", branch)
    assert message.splitlines()[0] == "Replace lateral obstacles with jump obstacles (#84)"
    assert f"Refs #84\nApproved proposal: {ref.approval_hash[:12]}\nFactory run: #{run.id}\n" \
           f"Diff SHA-256: {record.diff_sha256}" in message
    assert find_closing_keywords(message) == []
    pr_run_id = services.pull_requests.recorded_for(run.id).run_id
    message_file = Path(record.run_dir) / f"pull-request-r{pr_run_id}" / "commit-message.txt"
    assert not message_file.read_bytes().startswith(b"\xef\xbb\xbf")
    assert bare_git(origin, "show", f"{branch}:lib/main.dart") == CONTENT["lib/main.dart"].rstrip("\n")
    assert bare_git(origin, "show", f"{branch}:test/main_test.dart") == "// new test"

    push = pushes(pr_app)[0]
    assert push.args[-4:] == ["push", "--no-verify", str(origin), f"HEAD:refs/heads/{branch}"]
    basic = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert push.env["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: basic {basic}"
    assert (push.env["GIT_CONFIG_KEY_1"], push.env["GIT_CONFIG_VALUE_1"]) == ("credential.helper", "")
    assert (push.env["GIT_TERMINAL_PROMPT"], push.env["GCM_INTERACTIVE"]) == ("0", "never")
    for call in pr_app.config["runner"].calls:
        assert not any(TOKEN in arg or basic in arg for arg in call.args)
        if call is not push:
            assert basic not in call.env.values()
    commit = next(call for call in pr_app.config["runner"].calls if "commit" in call.args)
    assert commit.env["GIT_AUTHOR_NAME"] == commit.env["GIT_COMMITTER_NAME"] == "factory-bot[bot]"
    clone = settings.workspaces_dir / "octo__demo" / "repo"
    config_text = (clone / ".git" / "config").read_text(encoding="utf-8")
    assert "ghs_" not in config_text and "extraheader" not in config_text.lower()

    assert github_api.calls("POST") == [("POST", "/app/installations/77/access_tokens"),
                                        ("POST", "/repos/octo/demo/pulls")]
    pull_body = github_api.requests[-1][3]
    assert (pull_body["head"], pull_body["base"], pull_body["draft"]) == (branch, "dev", False)
    assert "Refs #84" in pull_body["body"] and find_closing_keywords(pull_body["body"]) == []
    assert only_reads(fake_github)

    stored = services.pull_requests.recorded_for(run.id)
    assert (stored.number, stored.state, stored.result, stored.bot_login, stored.pushed) == (
        101, "open", "opened", "factory-bot[bot]", True)
    assert stored.head_sha == bare_git(origin, "rev-parse", branch)
    pr_run = services.runs.get(stored.run_id)
    assert (pr_run.kind, pr_run.state) == (KIND_PULL_REQUEST, RunState.SUCCEEDED)
    assert services.development.record(run.id).workspace_state == "discarded" and not worktree.exists()
    assert not (settings.workspaces_dir / "octo__demo" / "wt" / f"i84-r{run.id}-pr").exists()
    assert git("branch", "--list", "factory/*", cwd=clone) == ""

    page = visible_text(client.get(f"/executions/{run.id}").get_data(as_text=True))
    assert "Pull request #101" in page and "Refresh status" in page and "Published for review." in page
    assert "Push branch and open pull request" not in page
    assert "Pull request #101" in visible_text(client.get("/issues/84").get_data(as_text=True))
    assert client.get(f"/executions/{pr_run.id}").headers["Location"].endswith(f"/executions/{run.id}#pull-request")
    for path in (f"/executions/{run.id}", "/issues/84", "/executions/"):
        assert_english(client, path)

    again = open_pr(client, run.id, record.diff_sha256)  # a second submit never opens a second pull request
    assert "Pull request #101 already exists; no second pull request was opened." in again
    assert github_api.calls("POST").count(("POST", "/repos/octo/demo/pulls")) == 1 and len(pushes(pr_app)) == 1

    project = services.projects.get("demo")
    services.projects.update("demo", project.model_copy(update={"dev_site_url": "https://octo.github.io/demo/dev/"}))
    fake_github.pulls_by_number[101] = PullRequestInfo(
        number=101, url="https://github.com/octo/demo/pull/101", state="merged", head_ref=branch,
        head_sha=stored.head_sha, base_ref="dev", merged_at=datetime(2026, 12, 28, 18, tzinfo=timezone.utc))
    fake_github.check_runs_by_sha[stored.head_sha] = [CheckRun(name="test", status="completed", conclusion="success"),
                                                     CheckRun(name="build", status="in_progress")]
    html = client.post(f"/executions/pull-requests/{stored.run_id}/refresh",
                       data={"csrf_token": set_csrf(client), "next": "/issues/84"}, follow_redirects=True)
    text = visible_text(html.get_data(as_text=True))
    assert "Pull request #101: Merged, 2 check runs. Read from GitHub (read-only)." in text
    assert "Merged into dev." in text and "Open the dev site" in text and "GitHub Actions" in text
    assert 'href="https://octo.github.io/demo/dev/"' in html.get_data(as_text=True)
    assert 'href="https://github.com/octo/demo/actions"' in html.get_data(as_text=True)
    assert "test" in text and "Success" in text and "In progress" in text
    assert only_reads(fake_github) and github_api.calls("POST").count(("POST", "/repos/octo/demo/pulls")) == 1


@pytest.mark.local_processes("git")
@pytest.mark.parametrize("folder_missing", [False, True], ids=["worktree-left-behind", "registration-left-behind"])
def test_failed_pr_cleans_up_and_retry_prunes_crash_leftovers(pr_app, fake_github, github_api, origin, folder_missing):
    client = pr_app.test_client()
    _, run, record = succeeded_run(client, pr_app, fake_github)
    services = svc(pr_app)
    workspace = services.development.workspace
    clone = workspace.clone_dir(run.repository)
    worktree = workspace.publish_worktree_dir(run.repository, run.issue_number, run.id)
    branch = record.branch
    remote_ref = f"refs/heads/{branch}"

    github_api.pull_status = 403
    html = open_pr(client, run.id, record.diff_sha256)
    assert "was pushed, but the pull request could not be opened" in html
    assert services.runs.list(kind=KIND_PULL_REQUEST)[0].state == RunState.FAILED
    assert remote_ref in refs(origin)
    assert not worktree.exists() and git("branch", "--list", branch, cwd=clone) == ""

    # Simulate the owner's deletion on the local bare origin and stale local state from an interrupted attempt.
    bare_git(origin, "update-ref", "-d", remote_ref)
    git("worktree", "add", "-b", branch, str(worktree), record.base_sha, cwd=clone)
    if folder_missing:
        shutil.rmtree(worktree)
    else:
        (worktree / "crash-leftover.txt").touch()
    github_api.pull_status = 201
    assert "Pull request #101 opened" in open_pr(client, run.id, record.diff_sha256)
    assert remote_ref in refs(origin)
    assert not worktree.exists() and git("branch", "--list", branch, cwd=clone) == ""


@pytest.mark.local_processes("git")
def test_a_double_submit_opens_one_pull_request(pr_app, fake_github, github_api, origin):
    client = pr_app.test_client()
    _, run, record = succeeded_run(client, pr_app, fake_github)
    services = svc(pr_app)
    project = services.projects.get("demo")
    results, errors = [], []

    def submit():
        try:
            results.append(services.pull_requests.publish(project, run.id, expected_diff_sha256=record.diff_sha256))
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=submit) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert errors == [] and sorted(result.created for result in results) == [False, True]
    assert {result.record.number for result in results} == {101}
    assert github_api.calls("POST").count(("POST", "/repos/octo/demo/pulls")) == 1 and len(pushes(pr_app)) == 1
    assert len(services.runs.list(kind=KIND_PULL_REQUEST)) == 1


@pytest.mark.local_processes("git")
def test_refusals_push_nothing(pr_app, fake_github, github_api, origin):
    client = pr_app.test_client()
    ref, run, record = succeeded_run(client, pr_app, fake_github)
    before = refs(origin)
    patch = Path(record.run_dir) / "diff.patch"
    original = patch.read_bytes()

    patch.write_bytes(original + b"\n")
    page = client.get(f"/executions/{run.id}").get_data(as_text=True)
    assert "diff.patch changed after the run" in page and 'aria-describedby="open-pr-blocked"' in page
    assert "diff.patch changed after the run" in preview(client, run.id)
    patch.write_bytes(original)

    worktree_file = Path(record.worktree_path) / "lib" / "main.dart"
    worktree_file.write_text("void main() { /* edited by hand */ }\n", encoding="utf-8")
    assert "The worktree changed after the run. Discard it or start a new run." in preview(client, run.id)
    assert "The worktree changed after the run." in open_pr(client, run.id, record.diff_sha256)
    worktree_file.write_text(CONTENT["lib/main.dart"], encoding="utf-8")

    branch = f"factory/issue-84-{ref.approval_hash[:8]}"
    fake_github.remote_branches.add(branch)
    html = preview(client, run.id)
    assert f"The branch {branch} already exists on GitHub, without a pull request, and its commit ffffffffffff is not one" in html
    assert "delete that branch on GitHub" in html
    assert "is not one that the Factory recorded" in open_pr(client, run.id, record.diff_sha256)
    fake_github.remote_branches.clear()

    original_issue = fake_github.issues[0]
    fake_github.issues[0] = make_issue(84, original_issue.title, "Edited after the approval.")
    assert "the approval no longer counts (Stale)" in preview(client, run.id)
    fake_github.issues[0] = original_issue

    analyze(client)  # a newer analysis supersedes the approved proposal
    assert "was superseded by a newer analysis" in open_pr(client, run.id, record.diff_sha256)

    assert github_api.calls("POST") == [] and pushes(pr_app) == [] and refs(origin) == before
    assert svc(pr_app).pull_requests.recorded_for(run.id) is None
    assert svc(pr_app).development.record(run.id).workspace_state == "present"  # nothing was removed
    assert only_reads(fake_github)


@pytest.mark.local_processes("git")
def test_an_existing_pull_request_is_recorded_and_shown_not_duplicated(pr_app, fake_github, github_api, origin):
    client = pr_app.test_client()
    services = svc(pr_app)
    ref, run, _ = succeeded_run(client, pr_app, fake_github)
    branch = f"factory/issue-84-{ref.approval_hash[:8]}"

    def on_github(number: int) -> None:
        fake_github.pull_requests[f"octo:{branch}"] = [PullRequestInfo(
            number=number, url=f"https://github.com/octo/demo/pull/{number}", state="open", head_ref=branch,
            head_sha="a" * 40, base_ref="dev", author_login="factory-bot[bot]")]

    # A pull request already recorded for another development run is never claimed by this one.
    other = services.runs.create("demo", 84, provider="github-app", model="factory-bot[bot]",
                                 prompt_version="pull-request/v1", kind=KIND_PULL_REQUEST)
    services.runs.start(other.id)
    services.runs.succeed(other.id, proposal_id=None, attempts=1, warnings_count=0)
    earlier = services.runs.list(kind="issue_analysis")[0].id
    services.pull_request_store.create(other.id, development_run_id=earlier, approval_hash=ref.approval_hash,
                                       branch=branch, base_branch="dev", base_sha="a" * 40, diff_sha256="b" * 64,
                                       title="Earlier (#84)")
    services.pull_request_store.update(other.id, number=55, url="https://github.com/octo/demo/pull/55")
    on_github(55)
    assert (f"Pull request #55 on {branch} was opened for execution #{earlier}, not for this run."
            in preview(client, run.id))
    assert services.pull_requests.recorded_for(run.id) is None

    on_github(57)
    html = preview(client, run.id)
    assert f"Pull request #57 already exists on GitHub for {branch}. It was recorded" in html
    assert "Pull request #57" in visible_text(html)
    preview(client, run.id)
    recorded = services.pull_requests.recorded_for(run.id)
    assert (recorded.number, recorded.result) == (57, "existing")
    assert len(services.runs.list(kind=KIND_PULL_REQUEST)) == 2
    assert "already exists; no second pull request was opened" in open_pr(client, run.id, "f" * 64)
    assert github_api.calls("POST") == [] and pushes(pr_app) == []


@pytest.mark.local_processes("git")
def test_only_the_latest_succeeded_run_of_an_approval_can_be_published(pr_app, fake_github, github_api):
    client = pr_app.test_client()
    _, first, _ = succeeded_run(client, pr_app, fake_github)
    pr_app.config["runner"].handlers["copilot"] = agent_writes({"lib/main.dart": "void main() { /* round 2 */ }\n"})
    assert "Feedback round started" in send_feedback(client, first.id, "Make it bigger.")
    second = development_runs(pr_app)[0]
    # While the feedback round is queued or running in the same worktree, nothing may remove that worktree.
    busy = f"Development run #{second.id} for this Issue is in progress."
    assert busy in client.get(f"/executions/{first.id}").get_data(as_text=True)
    assert busy in preview(client, first.id)
    assert svc(pr_app).development_worker.run_pending() == 1
    assert svc(pr_app).runs.get(second.id).state == RunState.SUCCEEDED
    page = client.get(f"/executions/{first.id}").get_data(as_text=True)
    assert f"Execution #{second.id} is a later succeeded run of the same approval" in page
    assert f"Execution #{second.id} is a later succeeded run" in preview(client, first.id)
    assert github_api.calls() == [] and pushes(pr_app) == []
    assert f'href="/executions/{second.id}/pull-request"' in client.get(f"/executions/{second.id}").get_data(
        as_text=True)


@pytest.mark.local_processes("git")
def test_discard_is_idempotent_when_the_folder_is_already_gone(pr_app, fake_github, settings):
    client = pr_app.test_client()
    _, run, record = succeeded_run(client, pr_app, fake_github)
    worktree = Path(record.worktree_path)
    shutil.rmtree(worktree)  # for example removed by hand
    html = client.post(f"/executions/{run.id}/discard", data={"csrf_token": set_csrf(client)},
                       follow_redirects=True).get_data(as_text=True)
    assert "Its folder was missing or incomplete, so git forgot it (git worktree prune)" in html
    clone = settings.workspaces_dir / "octo__demo" / "repo"
    assert git("worktree", "list", cwd=clone).count("\n") == 0 and git("branch", "--list", "factory/*", cwd=clone) == ""
    assert svc(pr_app).development.record(run.id).workspace_state == "discarded"
    again = client.post(f"/executions/{run.id}/discard", data={"csrf_token": set_csrf(client)},
                        follow_redirects=True).get_data(as_text=True)
    assert f"The workspace of execution #{run.id} was already discarded." in again


# ---------------------------------------------------------------- roadmap phase 1: interruptions and failures
# The evidence for docs/ACCEPTANCE_V1_PHASE_1.md.


class FactoryKilled(BaseException):
    """Stops the operation like a closed process: no `except Exception` handler records a result."""


@pytest.fixture
def reopen(settings, fake_github, fake_llm, origin, key_file, github_api):
    """Start the Factory again on the same database and workspaces folder."""
    opened = []

    def start_again():
        configured = settings.with_overrides(github_app_client_id=CLIENT_ID, github_app_private_key_path=key_file)
        runner = RecordingRunner()
        application = create_app(configured, github_reader=fake_github, llm_provider=fake_llm, process_runner=runner,
                                 clone_url=lambda repository: str(origin),
                                 github_writer=make_writer(key_file, github_api))
        application.config["runner"] = runner
        opened.append(application)
        return application

    yield start_again
    for application in opened:
        application.extensions["factory"].close()


def kill_during(monkeypatch, app, client, run, record, method: str) -> None:
    """Open the pull request and stop the Factory when it calls `method` of the GitHub App writer."""
    def killed(*args, **kwargs):
        raise FactoryKilled

    with monkeypatch.context() as patch:
        patch.setattr(GitHubAppWriter, method, killed)
        with pytest.raises(FactoryKilled):
            open_pr(client, run.id, record.diff_sha256)
    assert svc(app).runs.list(kind=KIND_PULL_REQUEST)[0].is_active  # nothing was recorded, as after a crash
    svc(app).close()


def publish_branch(fake_github, origin, branch: str) -> None:
    """Let the fake reader see the branch that the interrupted operation left on (local) GitHub."""
    fake_github.remote_branches.add(branch)
    fake_github.branch_shas[branch] = bare_git(origin, "rev-parse", f"refs/heads/{branch}")


@pytest.mark.local_processes("git")
def test_a_restart_before_the_push_can_be_retried_safely(pr_app, fake_github, github_api, origin, monkeypatch,
                                                         reopen):
    client = pr_app.test_client()
    _, run, record = succeeded_run(client, pr_app, fake_github)
    before = refs(origin)
    kill_during(monkeypatch, pr_app, client, run, record, "mint_token")
    assert refs(origin) == before

    second = reopen()
    interrupted = svc(second).runs.list(kind=KIND_PULL_REQUEST)[0]
    assert (interrupted.state, interrupted.error_code) == (RunState.INTERRUPTED, "INTERRUPTED_BY_RESTART")
    assert "Pull request #101 opened" in open_pr(second.test_client(), run.id, record.diff_sha256)
    assert refs(origin) - before == {f"refs/heads/{record.branch}"}
    assert github_api.calls("POST").count(("POST", "/repos/octo/demo/pulls")) == 1


@pytest.mark.local_processes("git")
def test_a_restart_after_the_push_never_pushes_or_opens_twice(pr_app, fake_github, github_api, origin, monkeypatch,
                                                              reopen):
    client = pr_app.test_client()
    _, run, record = succeeded_run(client, pr_app, fake_github)
    kill_during(monkeypatch, pr_app, client, run, record, "create_pull_request")
    publish_branch(fake_github, origin, record.branch)
    after_push = refs(origin)

    second = reopen()
    open_pr(second.test_client(), run.id, record.diff_sha256)
    assert pushes(second) == [] and refs(origin) == after_push
    assert github_api.calls("POST").count(("POST", "/repos/octo/demo/pulls")) <= 1


@pytest.mark.local_processes("git")
def test_a_restart_after_the_push_resumes_the_pull_request(pr_app, fake_github, github_api, origin, monkeypatch,
                                                           reopen):
    client = pr_app.test_client()
    _, run, record = succeeded_run(client, pr_app, fake_github)
    kill_during(monkeypatch, pr_app, client, run, record, "create_pull_request")
    publish_branch(fake_github, origin, record.branch)
    after_push = refs(origin)

    second = reopen()
    client = second.test_client()
    sha = fake_github.branch_shas[record.branch]
    html = preview(client, run.id)
    assert "Exactly 1 write" in html and f'name="resume_sha" value="{sha}"' in html
    assert "Push branch" not in html and "already on GitHub" in html
    assert_english(client, f"/executions/{run.id}/pull-request")
    assert "Pull request #101 opened" in open_pr(client, run.id, record.diff_sha256, resume_sha=sha)
    assert pushes(second) == [] and refs(origin) == after_push
    assert github_api.calls("POST").count(("POST", "/repos/octo/demo/pulls")) == 1
    stored = svc(second).pull_requests.recorded_for(run.id)
    assert (stored.result, stored.head_sha, stored.pushed) == ("opened", sha, True)
    worktree = svc(second).development.workspace.publish_worktree_dir(run.repository, run.issue_number, run.id)
    clone = svc(second).development.workspace.clone_dir(run.repository)
    assert not worktree.exists() and git("branch", "--list", "factory/*", cwd=clone) == ""


@pytest.mark.local_processes("git")
def test_a_push_that_was_never_recorded_is_recognised_by_its_commit(pr_app, fake_github, github_api, origin,
                                                                    monkeypatch):
    client = pr_app.test_client()
    _, run, record = succeeded_run(client, pr_app, fake_github)
    github_api.pull_status = 500
    assert "was pushed, but the pull request could not be opened" in open_pr(client, run.id, record.diff_sha256)
    publish_branch(fake_github, origin, record.branch)
    attempt = svc(pr_app).runs.list(kind=KIND_PULL_REQUEST)[0]
    svc(pr_app).pull_request_store.update(attempt.id, pushed=False)  # as if the Factory stopped right after the push

    # A second failure keeps the attempt resumable.
    html = open_pr(client, run.id, record.diff_sha256)
    assert "could not be opened" in html and "continues from it without pushing again" in html
    github_api.pull_status = 201
    assert "Pull request #101 opened" in open_pr(client, run.id, record.diff_sha256)
    assert len(pushes(pr_app)) == 1


@pytest.mark.local_processes("git")
def test_a_pushed_branch_is_resumed_only_for_the_same_commit_and_a_valid_approval(pr_app, fake_github, github_api,
                                                                                  origin):
    client = pr_app.test_client()
    _, run, record = succeeded_run(client, pr_app, fake_github)
    github_api.pull_status = 403
    open_pr(client, run.id, record.diff_sha256)
    publish_branch(fake_github, origin, record.branch)
    github_api.pull_status = 201
    sha, before = fake_github.branch_shas[record.branch], refs(origin)
    posts = len(github_api.calls("POST"))

    fake_github.branch_shas[record.branch] = "d" * 40  # someone added a commit to the branch
    assert "its commit dddddddddddd is not one that the Factory recorded" in open_pr(client, run.id,
                                                                                    record.diff_sha256)
    # The preview promised no push, and then the branch disappeared: confirming must not push.
    del fake_github.branch_shas[record.branch]
    fake_github.remote_branches.clear()
    assert "changed on GitHub after the preview" in open_pr(client, run.id, record.diff_sha256, resume_sha=sha)

    publish_branch(fake_github, origin, record.branch)
    attempt = svc(pr_app).runs.list(kind=KIND_PULL_REQUEST)[0]
    svc(pr_app).pull_request_store.update(attempt.id, diff_sha256="0" * 64)  # the commit holds another change
    assert "is not one that the Factory recorded" in open_pr(client, run.id, record.diff_sha256)
    svc(pr_app).pull_request_store.update(attempt.id, diff_sha256=record.diff_sha256)

    issue = fake_github.issues[0]
    fake_github.issues[0] = make_issue(84, issue.title, "Edited after the approval.")
    assert "the approval no longer counts (Stale)" in open_pr(client, run.id, record.diff_sha256)
    assert len(pushes(pr_app)) == 1 and refs(origin) == before and len(github_api.calls("POST")) == posts


@pytest.mark.local_processes("git")
def test_a_rate_limit_before_the_pull_request_writes_nothing_and_can_be_retried(pr_app, fake_github, github_api,
                                                                                origin):
    client = pr_app.test_client()
    _, run, record = succeeded_run(client, pr_app, fake_github)
    before = refs(origin)
    fake_github.comments_error = GitHubError("GitHub rate limit exceeded.", code="GITHUB_RATE_LIMITED")
    assert "GitHub rate limit exceeded." in preview(client, run.id)
    assert "GitHub rate limit exceeded." in open_pr(client, run.id, record.diff_sha256)
    assert github_api.calls("POST") == [] and pushes(pr_app) == [] and refs(origin) == before
    assert svc(pr_app).development.record(run.id).workspace_state == "present"

    fake_github.comments_error = None
    assert "Pull request #101 opened" in open_pr(client, run.id, record.diff_sha256)


@pytest.mark.local_processes("git")
def test_the_preview_warns_when_the_development_branch_moved(pr_app, fake_github):
    client = pr_app.test_client()
    _, run, record = succeeded_run(client, pr_app, fake_github)
    fake_github.compares[f"{record.base_sha}...dev"] = CompareResult(
        base="dev", head="dev", status="ahead", ahead_by=3, behind_by=0, total_commits=3)
    assert "3 commits" in visible_text(preview(client, run.id))

    fake_github.compares[f"{record.base_sha}...dev"] = CompareResult(base="dev", head="dev", status="identical")
    html = preview(client, run.id)
    assert "dev moved" not in visible_text(html) and "dev has not moved since" in html


@pytest.mark.local_processes("git")
def test_a_failed_comparison_does_not_block_the_pull_request(pr_app, fake_github):
    client = pr_app.test_client()
    _, run, record = succeeded_run(client, pr_app, fake_github)
    assert "Could not check whether dev moved" in preview(client, run.id)  # the fake has no comparison
    assert "Pull request #101 opened" in open_pr(client, run.id, record.diff_sha256)


@pytest.mark.local_processes("git")
def test_an_interrupted_feedback_round_with_a_live_agent_blocks_the_pull_request(pr_app, fake_github, github_api):
    client = pr_app.test_client()
    _, run, record = succeeded_run(client, pr_app, fake_github)
    services = svc(pr_app)
    services.development._is_alive = lambda pid: pid == 4321
    services.development._process_name = lambda pid: "claude.exe"
    round_2 = services.runs.create("demo", 84, provider="claude-code", model="opus",
                                   prompt_version="coding-task/v1", kind=KIND_DEVELOPMENT)
    services.development_store.create(round_2.id, proposal_id=record.proposal_id, approval_hash=record.approval_hash,
                                      approval_comment_url=None, base_branch="dev", run_dir=record.run_dir,
                                      requested_model=None, worktree_path=record.worktree_path, agent_pid=4321)
    services.runs.interrupt_active()
    assert "is still running: claude.exe, PID 4321" in open_pr(client, run.id, record.diff_sha256)
    assert github_api.calls("POST") == [] and Path(record.worktree_path).is_dir()


@pytest.mark.local_processes("git")
def test_a_refusal_never_denies_an_earlier_push(pr_app, fake_github):
    client = pr_app.test_client()
    _, run, record = succeeded_run(client, pr_app, fake_github)
    fake_github.remote_branches.add(record.branch)
    html = preview(client, run.id)
    assert f"The branch {record.branch} already exists on GitHub" in html
    assert "Nothing was pushed" not in html and "This attempt pushed nothing." in html
