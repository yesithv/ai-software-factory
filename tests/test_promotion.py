"""Slice 10: the promotion pull request from the development branch to the stable branch, opened by the GitHub App.

Offline: the read-only REST adapter and the App writer both talk to one in-memory GitHub (httpx.MockTransport), so
the real clients, their allowlists and their event hooks run. Nothing ever reaches GitHub.
"""

from __future__ import annotations

import json
import threading
from datetime import date
from urllib.parse import unquote

import httpx
import pytest

from app import create_app
from app.adapters.github_app import (_AUTH_SCOPE, PROMOTION_TOKEN_PERMISSIONS, _AuthScope, ensure_allowed_pull)
from app.adapters.github_rest import GitHubRestReader, compare_result
from app.domain.errors import GitHubError, WriteNotAllowed
from app.domain.states import KIND_DEVELOPMENT, KIND_PROMOTION, KIND_PULL_REQUEST, RunState
from app.schemas.promotion import CompareCommit, PromotionIssue
from app.services.promotion.content import (HOW_TO_MERGE, MAX_LISTED_COMMITS, TRUNCATED_COMMITS, PromotionInputs,
                                            build_promotion_content, closing_keyword_issues, closing_references,
                                            referenced_issues)
from app.services.pull_request.content import FINAL_LINE, MAX_BODY_CHARS, find_closing_keywords
from tests.conftest import set_csrf
from tests.test_pull_request import CLIENT_ID, TOKEN, key_file, make_writer, rsa_key  # noqa: F401
from tests.test_ui_language import assert_english, visible_text

DEV_SHA = "3189cc3" + "a" * 33
MOVED_SHA = "4" * 40
TODAY = date(2026, 12, 28)


def commit(sha: str, message: str, author: str = "octocat") -> dict:
    return {"sha": sha, "commit": {"message": message, "author": {"name": author.title()}}, "author": {"login": author}}


COMMITS = [
    commit("1" * 40, "Align the top bar icons (#94)\n\nRefs #94\nApproved proposal: d30b734c1234", "factory-bot[bot]"),
    commit("2" * 40, "Merge pull request #95 from octo/factory/issue-94-d30b734c\n\nAlign the top bar icons (#94)"),
    commit("3" * 40, "Tidy the README (#90)"),
    commit("5" * 40, "Guard the pause button\n\nFixes: #12"),
    commit("6" * 40, "Prepare the next level\n\nRefs #91"),
    commit("7" * 40, "Follow-up (#95)"),
]


def issue(number: int, title: str, state: str = "open", *, pull: bool = False) -> dict:
    raw = {"number": number, "title": title, "state": state, "body": "",
           "html_url": f"https://github.com/octo/demo/{'pull' if pull else 'issues'}/{number}"}
    if pull:
        raw["pull_request"] = {"merged_at": "2026-12-28T10:00:00Z"}
    return raw


class FakeGitHub:
    """One in-memory GitHub for the read-only adapter and the App writer, with GitHub's credential separation."""

    def __init__(self) -> None:
        self.dev_sha: str | None = DEV_SHA
        self.commits = list(COMMITS)
        self.behind_by = 2
        self.issues = {94: issue(94, "Align the top bar icons"), 90: issue(90, "Tidy the README"),
                       91: issue(91, "Next level", "closed"), 95: issue(95, "Align the top bar icons", pull=True),
                       12: issue(12, "Crash on pause")}
        self.pulls: dict[int, dict] = {}
        self.next_number = 96
        self.check_runs: dict[str, list[dict]] = {}
        self.requests: list[tuple[str, str, dict, dict, object]] = []

    # ---- helpers for tests
    def add_pull(self, head: str, base: str, *, state: str = "open", author: str = "factory-bot[bot]") -> int:
        number = self.next_number
        self.next_number += 1
        self.pulls[number] = {"number": number, "html_url": f"https://github.com/octo/demo/pull/{number}",
                              "state": state, "merged_at": None, "head": {"ref": head, "sha": self.dev_sha},
                              "base": {"ref": base}, "user": {"login": author}}
        return number

    def merge(self, number: int) -> None:
        self.pulls[number].update(state="closed", merged_at="2026-12-29T09:00:00Z")

    def writes(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _, _, _ in self.requests if method != "GET"]

    def bodies(self, path: str) -> list:
        return [body for method, request_path, _, _, body in self.requests if method == "POST" and request_path == path]

    # ---- the API
    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, unquote(request.url.path)
        params = dict(request.url.params)
        body = json.loads(request.content) if request.content else None
        self.requests.append((method, path, params, dict(request.headers), body))
        authorization = request.headers.get("authorization", "")
        app_endpoint = (method, path) in {("GET", "/app"), ("GET", "/repos/octo/demo/installation"),
                                          ("POST", "/app/installations/77/access_tokens")}
        if authorization.startswith("Bearer eyJ") != app_endpoint:
            return httpx.Response(401, json={"message": "Wrong credential for endpoint"})
        if method == "POST" and path == "/repos/octo/demo/pulls" and authorization != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"message": "Expected the minted installation credential"})
        route = (method, path)
        if route == ("GET", "/app"):
            return httpx.Response(200, json={"id": 9, "slug": "factory-bot"})
        if route == ("GET", "/repos/octo/demo/installation"):
            return httpx.Response(200, json={"id": 77, "repository_selection": "selected", "permissions": {
                "contents": "write", "pull_requests": "write", "metadata": "read"}})
        if route == ("GET", "/users/factory-bot[bot]"):
            return httpx.Response(200, json={"id": 4242, "login": "factory-bot[bot]"})
        if route == ("POST", "/app/installations/77/access_tokens"):
            return httpx.Response(201, json={"token": TOKEN})
        if route == ("GET", "/repos/octo/demo/git/ref/heads/dev"):
            if self.dev_sha is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"ref": "refs/heads/dev", "object": {"sha": self.dev_sha}})
        if method == "GET" and path in {"/repos/octo/demo/compare/main...dev", f"/repos/octo/demo/compare/main...{DEV_SHA}",
                                        f"/repos/octo/demo/compare/main...{MOVED_SHA}"}:
            return httpx.Response(200, json={
                "status": "diverged" if self.behind_by else "ahead", "ahead_by": len(self.commits),
                "behind_by": self.behind_by, "total_commits": len(self.commits), "commits": self.commits,
                "html_url": "https://github.com/octo/demo/compare/main...dev"})
        if route == ("GET", "/repos/octo/demo/pulls"):
            owner, _, head = params.get("head", "").partition(":")
            found = [pull for pull in self.pulls.values() if owner == "octo" and pull["head"]["ref"] == head
                     and ("base" not in params or pull["base"]["ref"] == params["base"])
                     and params.get("state", "open") in ("all", pull["state"])]
            return httpx.Response(200, json=found)
        if route == ("POST", "/repos/octo/demo/pulls"):
            if any(pull["state"] == "open" and pull["head"]["ref"] == body["head"]
                   and pull["base"]["ref"] == body["base"] for pull in self.pulls.values()):
                return httpx.Response(422, json={"message": "Validation Failed", "errors": [
                    {"message": f"A pull request already exists for octo:{body['head']}."}]})
            return httpx.Response(201, json=self.pulls[self.add_pull(body["head"], body["base"])])
        if method == "GET" and path.startswith("/repos/octo/demo/pulls/"):
            number = int(path.rsplit("/", 1)[1])
            if number in self.pulls:
                return httpx.Response(200, json=self.pulls[number])
        if method == "GET" and path.startswith("/repos/octo/demo/issues/"):
            number = int(path.rsplit("/", 1)[1])
            if number in self.issues:
                return httpx.Response(200, json=self.issues[number])
        if method == "GET" and path.endswith("/check-runs"):
            sha = path.split("/")[-2]
            return httpx.Response(200, json={"total_count": 0, "check_runs": self.check_runs.get(sha, [])})
        return httpx.Response(404, json={"message": "Not Found"})


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def promo(settings, fake_llm, fake_processes, key_file, github):
    configured = settings.with_overrides(github_app_client_id=CLIENT_ID, github_app_private_key_path=key_file)
    reader = GitHubRestReader(transport=httpx.MockTransport(github), cache_ttl_s=0)
    holder = {}
    writer = make_writer(key_file, github,
                         project_branches=lambda repository: holder["app"].extensions["factory"].projects
                         .branches_for(repository))
    application = create_app(configured, github_reader=reader, llm_provider=fake_llm, process_runner=fake_processes,
                             github_writer=writer)
    holder["app"] = application
    application.extensions["factory"].promotions._today = lambda: TODAY
    yield application
    application.extensions["factory"].close()
    reader.close()


def services(app):
    return app.extensions["factory"]


def merged_factory_pull_request(app, issue_number: int = 94, number: int = 95, base: str = "dev",
                                head_sha: str | None = None) -> None:
    """A Factory pull request recorded as merged into the development branch (as Refresh status records it)."""
    svc = services(app)
    run = svc.runs.create("demo", issue_number, provider="github-app", model="factory-bot[bot]",
                          prompt_version="pull-request/v1", kind=KIND_PULL_REQUEST)
    svc.runs.start(run.id)
    svc.runs.succeed(run.id, proposal_id=None, attempts=1, warnings_count=0)
    svc.pull_request_store.create(run.id, development_run_id=run.id, approval_hash="d30b734c" * 8,
                                  branch=f"factory/issue-{issue_number}-d30b734c", base_branch=base,
                                  base_sha="a" * 40, diff_sha256="b" * 64, title=f"Title (#{issue_number})",
                                  number=number, state="merged", result="opened", head_sha=head_sha)


def text(response) -> str:
    return visible_text(response.get_data(as_text=True))


def open_promotion(client, head_sha: str, issues: list[int]):
    return client.post("/projects/demo/promotion", data={"csrf_token": set_csrf(client), "head_sha": head_sha,
                                                         "selection": "1", "issue": [str(n) for n in issues]},
                       follow_redirects=True)


# ---------------------------------------------------------------- closing keywords and references


@pytest.mark.parametrize("message,expected", [
    ("Fixes: #12", [12]),
    ("closes #3", [3]),
    ("Resolved #7 and fix #8", [7, 8]),
    ("CLOSED #4\nfixes #4", [4]),
    ("Fixes octo/demo#12", [12]),
    ("closes: https://github.com/octo/demo/issues/9", [9]),
    ("Fixes other/repo#3", []),
    ("Align the icons (#94)", []),
    ("Refs #94", []),
    ("#94", []),
    ("Merge pull request #95 from octo/factory/issue-94-d30b734c", []),
    ("prefixes #5", []),
])
def test_closing_keywords_in_commit_messages(message, expected):
    assert closing_keyword_issues([CompareCommit(sha="a" * 40, message=message)], "octo/demo") == expected


def test_closing_keywords_for_other_repositories_are_reported_separately():
    commits = [CompareCommit(sha="a" * 40, message="Fixes Other/Repo#3, closes OCTO/demo#4 and fixes #5")]
    assert closing_references(commits, "octo/demo") == ([5, 4], ["Other/Repo#3"])


def test_references_are_parenthesized_or_refs_only():
    commits = [CompareCommit(sha="a" * 40, message=item.pop("message")) for item in (
        {"message": "Align the icons (#94)\n\nRefs #94"}, {"message": "Merge pull request #95 from x"},
        {"message": "refs #90, see #80"}, {"message": "Fixes #12"})]
    assert referenced_issues(commits) == [94, 90]


def test_compare_parsing_counts_and_commits():
    raw = {"status": "diverged", "ahead_by": 3, "behind_by": 2, "total_commits": 300,
           "html_url": "https://github.com/octo/demo/compare/main...dev",
           "commits": [commit("1" * 40, "First line\n\nBody"),
                       {"sha": "2" * 40, "commit": {"message": "", "author": {"name": "Git Author"}}, "author": None},
                       "not a commit"]}
    result = compare_result("main", "dev", raw)
    assert (result.ahead_by, result.behind_by, result.total_commits, result.complete) == (3, 2, 300, False)
    assert [(c.short_sha, c.first_line, c.author) for c in result.commits] == [
        ("1111111", "First line", "octocat"), ("2222222", "", "Git Author")]


def test_the_rest_reader_reads_promotion_data_with_get_only(github):
    reader = GitHubRestReader(transport=httpx.MockTransport(github))
    try:
        assert reader.branch_sha("octo/demo", "dev") == DEV_SHA
        result = reader.compare("octo/demo", "main", DEV_SHA)
        assert (result.ahead_by, result.behind_by, len(result.commits), result.complete) == (6, 2, 6, True)
        number = github.add_pull("dev", "main")
        github.add_pull("dev", "release")
        found = reader.find_pull_requests("octo/demo", "octo", "dev", base="main", state="open")
        assert [pull.number for pull in found] == [number]
        github.dev_sha = None
        assert reader.branch_sha("octo/demo", "dev") is None and not reader.branch_exists("octo/demo", "dev")
        for bad in ("main..dev", "a b", ""):
            with pytest.raises(GitHubError):
                reader.compare("octo/demo", bad, "dev")
        with pytest.raises(GitHubError):
            reader.find_pull_requests("octo/demo", "octo", "dev", state="merged")
    finally:
        reader.close()
    sent = [(method, path, params) for method, path, params, _, _ in github.requests]
    assert sent[:3] == [("GET", "/repos/octo/demo/git/ref/heads/dev", {}),
                        ("GET", f"/repos/octo/demo/compare/main...{DEV_SHA}", {}),
                        ("GET", "/repos/octo/demo/pulls", {"head": "octo:dev", "state": "open", "per_page": "30",
                                                           "base": "main"})]
    assert {method for method, _, _ in sent} == {"GET"}


# ---------------------------------------------------------------- title and body


def inputs(**overrides) -> PromotionInputs:
    values = dict(dev_branch="dev", stable_branch="main", head_sha=DEV_SHA, total_commits=6,
                  commits=compare_result("main", "dev", {"commits": COMMITS}).commits,
                  closing=[PromotionIssue(94, "Align the top bar icons", "u94", "factory")],
                  keyword=[PromotionIssue(12, "Crash on pause", "u12", "keyword")],
                  referenced=[PromotionIssue(90, "Tidy the README", "u90", "reference")], today=TODAY)
    values.update(overrides)
    return PromotionInputs(**values)


def test_title_and_body_close_only_the_ticked_issues():
    content = build_promotion_content(inputs())
    body = content.body
    assert content.title == "Promote dev to main (2026-12-28)" and content.closes == [94]
    assert body.startswith(f"Promotes 6 commits from `dev` at `{DEV_SHA[:12]}` to `main`.")
    sections = ["## Issues closed by this promotion", "## Issues that commit messages will also close",
                "## Other Issues referenced", "## Commits", "## How to merge"]
    assert [body.index(section) for section in sections] == sorted(body.index(section) for section in sections)
    assert "- Closes #94 — Align the top bar icons" in body and "- Refs #90 — Tidy the README" in body
    assert "- #12 — Crash on pause" in body and HOW_TO_MERGE in body and body.rstrip().endswith(FINAL_LINE)
    assert "- `1111111` Align the top bar icons (#\u200b94) — factory-bot\\[bot\\]" in body
    assert find_closing_keywords(body) == ["Closes #94"] and find_closing_keywords(content.title) == []

    none = build_promotion_content(inputs(closing=[], keyword=[], referenced=[]))
    assert "## Issues closed by this promotion\n\n_None._" in none.body and "will also close" not in none.body
    assert find_closing_keywords(none.body) == [] and none.closes == []


def test_untrusted_titles_and_commits_cannot_close_or_mention():
    evil = PromotionIssue(90, "Fixes #5 and closes https://github.com/octo/demo/issues/6 @someone", "u", "reference")
    commits = [CompareCommit(sha="9" * 40, message="Resolves #7 for @team", author="eve")]
    content = build_promotion_content(inputs(referenced=[evil], commits=commits, total_commits=1))
    assert find_closing_keywords(content.body) == ["Closes #94"]
    assert "@someone" not in content.body and "@team" not in content.body


def test_the_commit_list_is_capped_and_truncated_first():
    many = [CompareCommit(sha=f"{index:040x}", message=f"Commit {index} " + "x" * 300, author="a" * 80)
            for index in range(250)]
    keyword = [PromotionIssue(1000 + index, "k" * 300, "u", "keyword") for index in range(160)]
    capped = build_promotion_content(inputs(commits=many, total_commits=300, keyword=[]))
    assert capped.listed_commits == MAX_LISTED_COMMITS and "- … and 200 more" in capped.body
    assert not capped.truncated

    content = build_promotion_content(inputs(commits=many, total_commits=300, keyword=keyword))
    assert len(content.body) <= MAX_BODY_CHARS and content.truncated
    assert 0 < content.listed_commits < MAX_LISTED_COMMITS
    assert f"- … and {300 - content.listed_commits} more" in content.body and TRUNCATED_COMMITS in content.body
    assert "- Closes #94 — Align the top bar icons" in content.body and content.body.rstrip().endswith(FINAL_LINE)
    assert all(f"#{1000 + index} — " in content.body for index in range(160))  # Issue lists are never cut


# ---------------------------------------------------------------- the writer: allowlist and token


@pytest.mark.parametrize("head,base,allowed", [
    ("factory/issue-94-d30b734c", "dev", True),
    ("dev", "main", True),
    ("main", "dev", False),
    ("dev", "dev", False),
    ("main", "main", False),
    ("feature/x", "main", False),
    ("feature/x", "dev", False),
    ("factory/issue-94-d30b734c", "main", False),
    ("factory/issue-94-D30B734C", "dev", False),
    ("factory/issue-0-d30b734c", "dev", False),
    ("octo:dev", "main", False),
    ("dev", "release", False),
    (None, "main", False),
    ("dev", ["main"], False),
])
def test_the_pull_request_allowlist_is_two_branch_pairs(head, base, allowed):
    if allowed:
        ensure_allowed_pull(head, base, dev_branch="dev", stable_branch="main")
    else:
        with pytest.raises(WriteNotAllowed):
            ensure_allowed_pull(head, base, dev_branch="dev", stable_branch="main")


def test_the_writer_checks_head_and_base_against_the_project_before_sending(key_file, github):
    writer = make_writer(key_file, github)
    installation = writer.discover("octo/demo")
    token = writer.mint_token(installation, "octo/demo", permissions=PROMOTION_TOKEN_PERMISSIONS)
    before = list(github.requests)
    for head, base in (("main", "dev"), ("dev", "dev"), ("feature/x", "main"), ("develop", "main")):
        with pytest.raises(WriteNotAllowed):
            writer.create_pull_request("octo/demo", token, head=head, base=base, title="t", body="b")
    # The hook checks the JSON body that is actually sent, even when the method's own check is bypassed.
    for body in ({"head": "main", "base": "dev"}, {"head": "dev"}, ["dev", "main"]):
        with pytest.raises(WriteNotAllowed):
            writer._client.request("POST", "/repos/octo/demo/pulls", json=body,
                                   headers={"Authorization": f"Bearer {TOKEN}"},
                                   extensions={_AUTH_SCOPE: _AuthScope("octo/demo", False, ("dev", "main"))})
    with pytest.raises(WriteNotAllowed, match="no project branches"):
        writer._client.request("POST", "/repos/octo/demo/pulls", json={"head": "dev", "base": "main"},
                               extensions={_AUTH_SCOPE: _AuthScope("octo/demo", False)})
    assert github.requests == before
    unmanaged = make_writer(key_file, github, project_branches=lambda repository: None)
    with pytest.raises(WriteNotAllowed, match="no configured project"):
        unmanaged.create_pull_request("octo/demo", token, head="dev", base="main", title="t", body="b")
    assert github.requests == before
    info = writer.create_pull_request("octo/demo", token, head="dev", base="main", title="t", body="b")
    assert (info.head_ref, info.base_ref, github.writes()[-1]) == ("dev", "main", ("POST", "/repos/octo/demo/pulls"))


def test_the_promotion_token_asks_for_pull_requests_only(key_file, github):
    writer = make_writer(key_file, github)
    installation = writer.discover("octo/demo")
    writer.mint_token(installation, "octo/demo", permissions=PROMOTION_TOKEN_PERMISSIONS)
    writer.mint_token(installation, "octo/demo")
    bodies = github.bodies("/app/installations/77/access_tokens")
    assert bodies == [{"repositories": ["demo"], "permissions": {"pull_requests": "write"}},
                      {"repositories": ["demo"], "permissions": {"contents": "write", "pull_requests": "write"}}]
    before = list(github.requests)
    for permissions in ({"issues": "write"}, {"pull_requests": "admin"}, {}, {"contents": "write", "actions": "read"}):
        with pytest.raises(WriteNotAllowed):
            writer.mint_token(installation, "octo/demo", permissions=permissions)
    for body in ({"repositories": ["demo"], "permissions": {"pull_requests": "write", "issues": "write"}},
                 {"repositories": ["demo", "other"], "permissions": {"pull_requests": "write"}},
                 {"permissions": {"pull_requests": "write"}}):
        with pytest.raises(WriteNotAllowed):
            writer._client.request("POST", "/app/installations/77/access_tokens", json=body,
                                   extensions={_AUTH_SCOPE: _AuthScope("octo/demo", True)})
    assert github.requests == before


# ---------------------------------------------------------------- end to end (real reader and writer, mocked HTTP)


def test_promotion_end_to_end(promo, github):
    client = promo.test_client()
    merged_factory_pull_request(promo)

    page = client.get("/projects/demo")
    card = text(page)
    assert "Promotion to main" in card and "6 commits" in card and "2 commits" in card
    assert "Information only" in card and "None yet." in card
    assert 'href="/projects/demo/promotion"' in page.get_data(as_text=True)
    assert 'href="/projects/demo#promotion"' in client.get("/projects/").get_data(as_text=True)
    assert_english(client, "/projects/demo")

    html = client.get("/projects/demo/promotion").get_data(as_text=True)
    preview = visible_text(html)
    for expected in ("Open a pull request from\ndev\nto\nmain", DEV_SHA[:12], "6 commits", "factory-bot[bot]",
                     "Align the top bar icons (#94)", "Merge pull request #95 from octo/factory/issue-94-d30b734c",
                     "Tidy the README", "Crash on pause", "Promote dev to main (2026-12-28)",
                     "Closes #94 — Align the top bar icons", "Refs #90 — Tidy the README", "Create a merge commit",
                     FINAL_LINE, "Open promotion pull request", "Cancel", "Update preview"):
        assert expected in preview, expected
    assert 'value="94" checked' in html and 'value="90">' in html  # #94 ticked by default, #90 not
    assert "Next level" not in preview  # #91 is closed; #95 is a pull request
    assert_english(client, "/projects/demo/promotion")
    assert github.writes() == []  # the preview writes nothing

    updated = client.post("/projects/demo/promotion/preview",
                          data={"csrf_token": set_csrf(client), "selection": "1", "issue": ["90"]})
    assert "Closes #90 — Tidy the README" in text(updated) and "Refs #94 — Align the top bar icons" in text(updated)
    assert github.writes() == []

    result = text(open_promotion(client, DEV_SHA, [94]))
    assert ("Promotion pull request #96 opened from dev to main by factory-bot[bot]. Review, approve and merge it on "
            "GitHub with Create a merge commit; the Factory never merges.") in result
    assert github.writes() == [("POST", "/app/installations/77/access_tokens"), ("POST", "/repos/octo/demo/pulls")]
    assert github.bodies("/app/installations/77/access_tokens")[0]["permissions"] == {"pull_requests": "write"}
    sent = github.bodies("/repos/octo/demo/pulls")[0]
    assert (sent["head"], sent["base"], sent["draft"], sent["title"]) == ("dev", "main", False,
                                                                          "Promote dev to main (2026-12-28)")
    assert find_closing_keywords(sent["body"]) == ["Closes #94"] and "Refs #90" in sent["body"]
    assert "- #12 — Crash on pause" in sent["body"]

    svc = services(promo)
    record = svc.promotions.latest(svc.projects.get("demo"))
    assert (record.number, record.state, record.result, record.head_sha) == (96, "open", "opened", DEV_SHA)
    assert (record.closing_issues, record.keyword_issues, record.referenced_issues) == ([94], [12], [90])
    run = svc.runs.get(record.run_id)
    assert (run.kind, run.state, run.issue_number) == (KIND_PROMOTION, RunState.SUCCEEDED, 0)
    assert client.get(f"/executions/{run.id}").headers["Location"].endswith("/projects/demo#promotion")
    card = text(client.get("/projects/demo"))
    assert "Promotion pull request #96 is open. Review and merge it on GitHub" in card
    for path in ("/executions/", "/"):
        assert_english(client, path)
    assert "Promote dev to main" in text(client.get("/executions/"))

    again = text(open_promotion(client, DEV_SHA, [94]))  # a second submit returns the same pull request
    assert "Promotion pull request #96 already exists; no second pull request was opened." in again
    assert github.writes().count(("POST", "/repos/octo/demo/pulls")) == 1

    github.merge(96)
    github.issues[94]["state"] = "closed"
    github.check_runs[DEV_SHA] = [{"name": "test", "status": "completed", "conclusion": "success"},
                                  {"name": "build", "status": "completed", "conclusion": "success"}]
    refreshed = text(client.post(f"/projects/demo/promotion/{run.id}/refresh",
                                 data={"csrf_token": set_csrf(client)}, follow_redirects=True))
    assert "Promotion pull request #96: Merged, 2 check runs. Read from GitHub (read-only)." in refreshed
    assert "Merged into main." in refreshed and "GitHub Actions" in refreshed and "Closed" in refreshed
    assert "still exists on GitHub" in refreshed and "was deleted after the merge" not in refreshed
    assert "Close it on GitHub" not in refreshed

    svc.projects.update("demo", svc.projects.get("demo").model_copy(
        update={"stable_site_url": "https://octo.github.io/demo/"}))
    github.issues[94]["state"] = "open"
    github.dev_sha = None  # the branch-deletion workflow removed dev
    html = client.post(f"/projects/demo/promotion/{run.id}/refresh", data={"csrf_token": set_csrf(client)},
                       follow_redirects=True).get_data(as_text=True)
    refreshed = visible_text(html)
    assert ("The dev branch was deleted after the merge. Open the pull request on GitHub and click Restore branch."
            in refreshed)
    assert 'href="https://octo.github.io/demo/"' in html and "Open the production site" in refreshed
    assert "Still open" in refreshed and 'href="https://github.com/octo/demo/issues/94"' in html
    assert "Close it on GitHub" in refreshed
    assert_english(client, "/projects/demo")
    assert github.writes() == [("POST", "/app/installations/77/access_tokens"), ("POST", "/repos/octo/demo/pulls")]


def test_preconditions_refuse_and_write_nothing(promo, github):
    client = promo.test_client()
    svc = services(promo)
    project = svc.projects.get("demo")

    github.commits = []
    card = text(client.get("/projects/demo"))
    assert "dev has no commits that main does not have; there is nothing to promote." in card
    assert "there is nothing to promote" in text(client.get("/projects/demo/promotion", follow_redirects=True))
    github.commits = list(COMMITS)

    development = svc.runs.create("demo", 84, provider="copilot", model="m", prompt_version="v", kind=KIND_DEVELOPMENT)
    blocked = f"Development run #{development.id} of this project is in progress."
    assert blocked in text(client.get("/projects/demo"))
    assert blocked in text(client.get("/projects/demo/promotion", follow_redirects=True))
    assert f"Development run #{development.id} of this project is in progress" in text(
        open_promotion(client, DEV_SHA, []))
    svc.runs.fail(development.id, code="INTERRUPTED_BY_RESTART", message="stopped")

    plan = svc.promotions.preview(project)
    assert plan.head_sha == DEV_SHA and plan.ticked == [] and [c.number for c in plan.candidates] == [94, 90]
    assert {issue.source for issue in plan.candidates} == {"reference"}  # no Factory pull request merged into dev
    github.dev_sha = MOVED_SHA  # dev moved between the preview and the confirm click
    assert "dev moved since the preview. Prepare the promotion again." in text(open_promotion(client, DEV_SHA, []))
    github.dev_sha = DEV_SHA
    assert "The Issues to close changed since the preview" in text(open_promotion(client, DEV_SHA, [91]))
    assert "did not include the head commit" in text(client.post("/projects/demo/promotion", data={
        "csrf_token": set_csrf(client), "head_sha": "abc", "selection": "1"}, follow_redirects=True))

    svc.pull_requests.readiness._settings = svc.settings.with_overrides(github_app_client_id=None)
    assert "The GitHub App is not configured: FACTORY_GITHUB_APP_CLIENT_ID is not set." in text(
        client.get("/projects/demo"))
    assert github.writes() == [] and svc.promotions.latest(project) is None
    assert [run for run in svc.runs.list(kind=KIND_PROMOTION)] == []


def test_factory_issues_are_ticked_only_when_their_change_is_in_the_promotion(promo, github):
    merged_factory_pull_request(promo)  # #94 (pull request #95): its commits reference (#94)
    merged_factory_pull_request(promo, issue_number=80, number=81)  # promoted earlier but left open
    merged_factory_pull_request(promo, issue_number=70, number=97)  # only its merge commit names it
    merged_factory_pull_request(promo, issue_number=60, number=98, head_sha="5" * 40)  # its head commit is listed
    merged_factory_pull_request(promo, issue_number=50, number=99, base="release")  # not merged into dev
    for number, title in ((80, "Earlier change already on main"), (70, "Merged only"), (60, "Head listed"),
                          (50, "Other base")):
        github.issues[number] = issue(number, title)
    github.commits = list(COMMITS) + [commit("9" * 40, "Merge pull request #97 from octo/factory/issue-70-abcdef12"),
                                      commit("a" * 40, "Sync the docs\n\nFixes other/repo#3")]
    svc = services(promo)
    plan = svc.promotions.preview(svc.projects.get("demo"))
    assert [(issue.number, issue.source) for issue in plan.candidates] == [
        (60, "factory"), (70, "factory"), (80, "factory-elsewhere"), (94, "factory"), (90, "reference")]
    assert plan.ticked == [60, 70, 94] and sorted(plan.content.closes) == [60, 70, 94]
    assert "Commit messages also close Issues in other repositories when merged into main: other/repo#3." in plan.warnings
    preview = text(promo.test_client().get("/projects/demo/promotion"))
    assert "but its commits are not in this promotion (already on main, or reverted)" in preview
    assert "other/repo#3" in preview and github.writes() == []


def test_an_open_promotion_on_github_is_recorded_not_duplicated(promo, github):
    client = promo.test_client()
    svc = services(promo)
    number = github.add_pull("dev", "main", author="yesithv")
    github.add_pull("dev", "release")  # another base is not a promotion to main

    html = text(client.get("/projects/demo/promotion", follow_redirects=True))
    assert (f"Promotion pull request #{number} from dev to main is already open on GitHub. It was recorded and is "
            "shown below; nothing was written.") in html
    assert "Found on GitHub and recorded (author yesithv)" in html
    client.get("/projects/demo/promotion", follow_redirects=True)
    assert len(svc.runs.list(kind=KIND_PROMOTION)) == 1
    assert "already exists; no second pull request was opened" in text(open_promotion(client, DEV_SHA, [94]))
    assert github.writes() == []


def test_a_double_submit_opens_one_pull_request(promo, github):
    merged_factory_pull_request(promo)
    svc = services(promo)
    project = svc.projects.get("demo")
    results, errors = [], []

    def submit():
        try:
            results.append(svc.promotions.open(project, expected_head_sha=DEV_SHA, ticked=[94]))
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=submit) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == [] and sorted(result.created for result in results) == [False, True]
    assert {result.record.number for result in results} == {96}
    assert github.writes().count(("POST", "/repos/octo/demo/pulls")) == 1
    assert len(svc.runs.list(kind=KIND_PROMOTION)) == 1


def test_a_pull_request_that_github_reports_as_existing_is_recorded(promo, github):
    svc = services(promo)
    project = svc.projects.get("demo")
    original = github.__call__

    def racing(request: httpx.Request) -> httpx.Response:  # someone opened it between the check and the POST
        if request.method == "POST" and request.url.path == "/repos/octo/demo/pulls" and not github.pulls:
            github.add_pull("dev", "main", author="yesithv")
        return original(request)

    svc.github_writer._client._transport = httpx.MockTransport(racing)
    result = svc.promotions.open(project, expected_head_sha=DEV_SHA, ticked=[])
    assert (result.created, result.record.number, result.record.result) == (False, 96, "existing")
    assert svc.runs.get(result.record.run_id).state == RunState.SUCCEEDED


def test_a_failed_promotion_shows_its_error_and_can_be_retried(promo, github):
    client = promo.test_client()
    svc = services(promo)
    original = github.__call__

    def forbidden(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/repos/octo/demo/pulls":
            return httpx.Response(403, json={"message": "Resource not accessible by integration"})
        return original(request)

    svc.github_writer._client._transport = httpx.MockTransport(forbidden)
    assert "The promotion pull request could not be opened" in text(open_promotion(client, DEV_SHA, []))
    failed = svc.runs.list(kind=KIND_PROMOTION)[0]
    assert failed.state == RunState.FAILED and failed.error_code == "PROMOTION_FAILED"
    detail = text(client.get(f"/executions/{failed.id}"))
    assert "This execution failed" in detail and "No pull request was opened" in detail
    assert_english(client, f"/executions/{failed.id}")
    svc.github_writer._client._transport = httpx.MockTransport(github)
    assert "Promotion pull request #96 opened" in text(open_promotion(client, DEV_SHA, []))
