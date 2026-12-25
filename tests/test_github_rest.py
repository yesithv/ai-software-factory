"""GitHubRestReader tests using httpx.MockTransport (no real network)."""

from __future__ import annotations

import json

import httpx
import pytest

from app.adapters.github_rest import GitHubRestReader
from app.domain.errors import GitHubError, ReadOnlyViolation

REPO = "octo/demo"


def raw_issue(number: int, *, title: str = "Issue", body: str | None = "Body", labels=(), pull_request: bool = False):
    data = {
        "number": number,
        "node_id": f"I_{number}",
        "title": title,
        "body": body,
        "html_url": f"https://github.com/{REPO}/issues/{number}",
        "state": "open",
        "labels": [{"name": name} for name in labels],
        "user": {"login": "octocat"},
        "comments": 2,
        "created_at": "2024-05-01T10:00:00Z",
        "updated_at": "2024-05-02T10:00:00Z",
    }
    if pull_request:
        data["pull_request"] = {"url": "https://api.github.com/pulls/1"}
    return data


class Recorder:
    def __init__(self, handler):
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


def make_reader(handler, **kwargs) -> tuple[GitHubRestReader, Recorder]:
    recorder = Recorder(handler)
    reader = GitHubRestReader(transport=httpx.MockTransport(recorder), **kwargs)
    return reader, recorder


def rate_headers(remaining: int = 59) -> dict[str, str]:
    return {"x-ratelimit-limit": "60", "x-ratelimit-remaining": str(remaining), "x-ratelimit-reset": "1714650000"}


def test_lists_open_issues_and_filters_pull_requests():
    def handler(request):
        assert request.url.path == f"/repos/{REPO}/issues"
        assert request.url.params["state"] == "open"
        return httpx.Response(200, json=[raw_issue(1, labels=("bug",)), raw_issue(2, pull_request=True), raw_issue(3, body=None)],
                              headers=rate_headers())

    reader, _ = make_reader(handler)
    result = reader.list_open_issues(REPO)

    assert [issue.number for issue in result.issues] == [1, 3]
    assert result.issues[0].labels == ["bug"]
    assert result.issues[1].body == ""
    assert result.auth_mode == "anonymous"
    assert result.rate_limit.remaining == 59
    assert reader.last_rate_limit.limit == 60


def test_follows_pagination_until_no_next_link():
    def handler(request):
        page = int(request.url.params["page"])
        link = f'<https://api.github.com/repos/{REPO}/issues?page={page + 1}>; rel="next"' if page < 3 else ""
        return httpx.Response(200, json=[raw_issue(page * 10)], headers={"link": link})

    reader, recorder = make_reader(handler)
    result = reader.list_open_issues(REPO)

    assert [issue.number for issue in result.issues] == [10, 20, 30]
    assert len(recorder.requests) == 3
    assert result.truncated is False


def test_marks_result_truncated_when_page_limit_is_reached():
    def handler(request):
        page = int(request.url.params["page"])
        return httpx.Response(200, json=[raw_issue(page)], headers={"link": '<https://x>; rel="next"'})

    reader, recorder = make_reader(handler, max_pages=2)
    result = reader.list_open_issues(REPO)

    assert len(recorder.requests) == 2
    assert result.truncated is True


def test_sends_bearer_token_only_when_configured():
    seen: list[str | None] = []

    def handler(request):
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json=[])

    anonymous, _ = make_reader(handler)
    anonymous.list_open_issues(REPO)
    with_token, _ = make_reader(handler, token="ghp_" + "a" * 36)
    with_token.list_open_issues(REPO)

    assert seen[0] is None
    assert seen[1] == "Bearer ghp_" + "a" * 36
    assert anonymous.auth_mode == "anonymous"
    assert with_token.auth_mode == "token"


def test_uses_cache_until_force_refresh():
    clock = [1000.0]

    def handler(request):
        return httpx.Response(200, json=[raw_issue(1)])

    reader, recorder = make_reader(handler, cache_ttl_s=60, clock=lambda: clock[0])
    first = reader.list_open_issues(REPO)
    second = reader.list_open_issues(REPO)
    assert len(recorder.requests) == 1
    assert first.from_cache is False and second.from_cache is True

    reader.list_open_issues(REPO, force_refresh=True)
    assert len(recorder.requests) == 2

    clock[0] += 61
    reader.list_open_issues(REPO)
    assert len(recorder.requests) == 3


def test_get_issue_returns_snapshot_with_stable_hash():
    def handler(request):
        assert request.url.path == f"/repos/{REPO}/issues/84"
        return httpx.Response(200, json=raw_issue(84, title="Obstacles", body="Line 1\r\nLine 2"))

    reader, _ = make_reader(handler)
    issue = reader.get_issue(REPO, 84)

    assert issue.number == 84
    assert issue.author == "octocat"
    assert issue.comments == 2
    assert len(issue.body_hash) == 64
    assert issue.body_hash == reader.get_issue(REPO, 84).body_hash


def test_get_issue_rejects_pull_requests():
    reader, _ = make_reader(lambda request: httpx.Response(200, json=raw_issue(9, pull_request=True)))
    with pytest.raises(GitHubError) as info:
        reader.get_issue(REPO, 9)
    assert info.value.code == "GITHUB_NOT_FOUND"


@pytest.mark.parametrize(
    ("status", "body", "headers", "token", "code"),
    [
        (401, {"message": "Bad credentials"}, {}, "ghp_" + "b" * 36, "GITHUB_AUTH_REQUIRED"),
        (403, {"message": "Resource not accessible"}, {"x-ratelimit-remaining": "40"}, None, "GITHUB_FORBIDDEN"),
        (403, {"message": "API rate limit exceeded for 1.2.3.4"}, {"x-ratelimit-remaining": "0"}, None, "GITHUB_RATE_LIMITED"),
        (429, {"message": "Too many requests"}, {}, None, "GITHUB_RATE_LIMITED"),
        (404, {"message": "Not Found"}, {}, None, "GITHUB_NOT_FOUND"),
        (410, {"message": "Issues are disabled for this repo"}, {}, None, "GITHUB_NOT_FOUND"),
        (500, {"message": "Server error"}, {}, None, "GITHUB_UNAVAILABLE"),
    ],
)
def test_maps_http_errors_to_actionable_codes(status, body, headers, token, code):
    reader, _ = make_reader(lambda request: httpx.Response(status, json=body, headers=headers), token=token)
    with pytest.raises(GitHubError) as info:
        reader.list_open_issues(REPO)
    assert info.value.code == code
    assert info.value.info.guidance
    if token:
        assert token not in info.value.message and token not in (info.value.detail or "")


def test_not_found_suggests_token_for_private_repositories_when_anonymous():
    reader, _ = make_reader(lambda request: httpx.Response(404, json={"message": "Not Found"}))
    with pytest.raises(GitHubError) as info:
        reader.list_open_issues(REPO)
    assert "GITHUB_TOKEN" in info.value.message


def test_maps_timeouts_and_network_errors():
    def timeout(request):
        raise httpx.ReadTimeout("timed out", request=request)

    def refused(request):
        raise httpx.ConnectError("connection refused", request=request)

    for handler in (timeout, refused):
        reader, _ = make_reader(handler)
        with pytest.raises(GitHubError) as info:
            reader.list_open_issues(REPO)
        assert info.value.code == "GITHUB_UNAVAILABLE"


def test_explains_tls_inspection_certificate_failures():
    def handler(request):
        raise httpx.ConnectError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate in certificate chain",
            request=request,
        )

    reader, _ = make_reader(handler)
    with pytest.raises(GitHubError) as info:
        reader.list_open_issues(REPO)
    assert "FACTORY_CA_BUNDLE" in info.value.message
    assert "CERTIFICATE_VERIFY_FAILED" in info.value.detail


def test_rejects_invalid_json_and_unexpected_shapes():
    reader, _ = make_reader(lambda request: httpx.Response(200, content=b"<html>", headers={"content-type": "text/html"}))
    with pytest.raises(GitHubError):
        reader.list_open_issues(REPO)
    reader, _ = make_reader(lambda request: httpx.Response(200, json={"not": "a list"}))
    with pytest.raises(GitHubError):
        reader.list_open_issues(REPO)


@pytest.mark.parametrize("repository", ["", "octo", "octo/demo/extra", "../etc/passwd", "octo/de mo"])
def test_rejects_invalid_repository_identifiers(repository):
    reader, recorder = make_reader(lambda request: httpx.Response(200, json=[]))
    with pytest.raises(GitHubError) as info:
        reader.list_open_issues(repository)
    assert info.value.code == "INVALID_INPUT"
    assert recorder.requests == []


@pytest.mark.parametrize("number", [0, -1, 2**31])
def test_rejects_invalid_issue_numbers(number):
    reader, recorder = make_reader(lambda request: httpx.Response(200, json={}))
    with pytest.raises(GitHubError):
        reader.get_issue(REPO, number)
    assert recorder.requests == []


@pytest.mark.parametrize("method", ["POST", "PATCH", "PUT", "DELETE"])
def test_blocks_every_write_method(method):
    reader, recorder = make_reader(lambda request: httpx.Response(200, json={}))
    with pytest.raises(ReadOnlyViolation):
        reader._client.request(method, f"/repos/{REPO}/issues/1", content=json.dumps({"state": "closed"}))
    assert recorder.requests == []


def test_check_status_anonymous_reports_rate_limit_and_repository():
    def handler(request):
        if request.url.path == "/rate_limit":
            return httpx.Response(200, json={"resources": {"core": {"limit": 60, "remaining": 42, "reset": 1714650000}}})
        if request.url.path == f"/repos/{REPO}":
            return httpx.Response(200, json={"full_name": REPO, "html_url": f"https://github.com/{REPO}", "private": False,
                                             "default_branch": "main", "has_issues": True})
        raise AssertionError(f"Unexpected request to {request.url.path}")

    reader, recorder = make_reader(handler)
    status = reader.check_status(REPO)

    assert status.ok is True
    assert status.rate_limit.remaining == 42
    assert status.repository.default_branch == "main"
    assert "anonymous" in status.message
    assert all(request.url.path != "/user" for request in recorder.requests)


def test_check_status_with_token_identifies_user_and_reports_failures():
    def handler(request):
        if request.url.path == "/rate_limit":
            return httpx.Response(200, json={"resources": {"core": {"limit": 5000, "remaining": 4999}}})
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "yesithv"})
        return httpx.Response(404, json={"message": "Not Found"})

    reader, _ = make_reader(handler, token="ghp_" + "c" * 36)
    status = reader.check_status(REPO)

    assert status.ok is False
    assert status.authenticated_as == "yesithv"
    assert status.error_code == "GITHUB_NOT_FOUND"


# ---------------------------------------------------------------- evidence (Slice 6)


def search_item(number, *, title="Pause crash", pull_request=None, state="closed", state_reason=None):
    data = raw_issue(number, title=title)
    data.update({"state": state, "state_reason": state_reason, "closed_at": "2026-12-01T10:00:00Z"})
    if pull_request is not None:
        data["pull_request"] = pull_request
    return data


def test_search_sends_the_query_and_parses_issues_and_merged_pull_requests():
    query = f"repo:{REPO} is:issue (pause OR crash)"

    def handler(request):
        assert request.method == "GET" and request.url.path == "/search/issues"
        assert request.url.params["q"] == query and request.url.params["per_page"] == "30"
        return httpx.Response(200, json={"total_count": 2, "incomplete_results": False, "items": [
            search_item(10, state_reason="completed"),
            search_item(20, pull_request={"merged_at": "2026-12-02T10:00:00Z"}),
        ]})

    reader, _ = make_reader(handler, sleep=lambda s: None)
    result = reader.search_issues(REPO, query)
    issue, pull = result.items
    assert (issue.kind, issue.state_reason, issue.merged_at) == ("issue", "completed", None)
    assert pull.kind == "pr" and pull.merged_at is not None
    assert result.total_count == 2 and result.incomplete_results is False and result.from_cache is False


def test_search_must_stay_within_the_project_repository():
    reader, recorder = make_reader(lambda request: httpx.Response(200, json={"items": []}))
    with pytest.raises(GitHubError) as info:
        reader.search_issues(REPO, "is:issue (pause OR crash)")
    assert info.value.code == "INVALID_INPUT" and recorder.requests == []


def test_search_results_are_cached_per_query_until_the_ttl_expires():
    clock = [1000.0]
    reader, recorder = make_reader(lambda request: httpx.Response(200, json={"total_count": 0, "items": []}),
                                   clock=lambda: clock[0], evidence_cache_ttl_s=600, sleep=lambda s: None)
    query = f"repo:{REPO} is:issue (pause)"
    reader.search_issues(REPO, query)
    assert reader.search_issues(REPO, query).from_cache is True
    reader.search_issues(REPO, f"repo:{REPO} is:pr is:merged (pause)")
    assert len(recorder.requests) == 2
    clock[0] += 601
    reader.search_issues(REPO, query)
    assert len(recorder.requests) == 3


def test_incomplete_search_results_are_reported():
    reader, _ = make_reader(lambda request: httpx.Response(200, json={"total_count": 9, "incomplete_results": True,
                                                                      "items": []}), sleep=lambda s: None)
    assert reader.search_issues(REPO, f"repo:{REPO} is:issue (pause)").incomplete_results is True


def test_search_pacing_defaults_depend_on_the_token_and_can_be_overridden():
    handler = lambda request: httpx.Response(200, json={"items": []})  # noqa: E731
    assert make_reader(handler)[0].search_per_minute == 8
    assert make_reader(handler, token="ghp_" + "d" * 36)[0].search_per_minute == 25
    assert make_reader(handler, search_max_per_minute=3)[0].search_per_minute == 3


def test_search_pacer_waits_when_the_one_minute_window_is_full():
    clock = [0.0]
    waits: list[float] = []

    def sleep(seconds):
        waits.append(seconds)
        clock[0] += seconds

    reader, recorder = make_reader(lambda request: httpx.Response(200, json={"items": []}), clock=lambda: clock[0],
                                   search_max_per_minute=2, evidence_cache_ttl_s=0, sleep=sleep)
    for index in range(3):
        clock[0] += 5
        reader.search_issues(REPO, f"repo:{REPO} is:issue (term{index})")
    assert waits == [50.0]  # first request at t=5, third requested at t=15: wait until t=65
    assert len(recorder.requests) == 3


@pytest.mark.parametrize("status, headers, expected_wait", [
    (429, {"retry-after": "3"}, 3.0),
    (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1010"}, 11.0),
    (403, {"retry-after": "2"}, 2.0),  # secondary rate limit
])
def test_rate_limited_evidence_requests_wait_once_and_retry(status, headers, expected_wait):
    responses = [httpx.Response(status, json={"message": "API rate limit exceeded"}, headers=headers),
                 httpx.Response(200, json={"total_count": 0, "items": []})]
    waits: list[float] = []
    reader, recorder = make_reader(lambda request: responses.pop(0), sleep=waits.append, wall_clock=lambda: 1000.0)
    reader.search_issues(REPO, f"repo:{REPO} is:issue (pause)")
    assert len(recorder.requests) == 2 and waits[-1] == expected_wait


def test_rate_limit_that_persists_or_needs_a_long_wait_is_reported():
    limited = lambda request: httpx.Response(429, json={"message": "slow down"}, headers={"retry-after": "1"})  # noqa: E731
    reader, recorder = make_reader(limited, sleep=lambda s: None)
    with pytest.raises(GitHubError) as info:
        reader.search_issues(REPO, f"repo:{REPO} is:issue (pause)")
    assert info.value.code == "GITHUB_RATE_LIMITED" and len(recorder.requests) == 2

    hourly = lambda request: httpx.Response(429, json={"message": "slow down"}, headers={"retry-after": "3600"})  # noqa: E731
    reader, recorder = make_reader(hourly, sleep=lambda s: pytest.fail("must not wait an hour"))
    with pytest.raises(GitHubError):
        reader.issue_timeline(REPO, 1)
    assert len(recorder.requests) == 1


def test_timeline_keeps_same_repository_cross_references_and_closing_commits():
    events = [
        {"event": "labeled"},
        {"event": "cross-referenced", "source": {"issue": {**search_item(30, pull_request={"merged_at": None}),
                                                           "repository_url": f"https://api.github.com/repos/{REPO}"}}},
        {"event": "cross-referenced", "source": {"issue": {**search_item(31),
                                                           "repository_url": "https://api.github.com/repos/other/repo"}}},
        {"event": "closed", "commit_id": "a" * 40, "commit_url": f"https://api.github.com/repos/{REPO}/commits/{'a' * 40}"},
        {"event": "closed", "commit_id": "b" * 40, "commit_url": f"https://api.github.com/repos/other/repo/commits/{'b' * 40}"},
        {"event": "closed", "commit_id": None},
    ]

    def handler(request):
        assert request.url.path == f"/repos/{REPO}/issues/7/timeline"
        page = int(request.url.params["page"])
        link = {"link": '<https://x?page=2>; rel="next"'} if page == 1 else {}
        return httpx.Response(200, json=events[:3] if page == 1 else events[3:], headers=link)

    reader, recorder = make_reader(handler)
    links = reader.issue_timeline(REPO, 7)
    assert [item.number for item in links.cross_references] == [30]
    assert links.cross_references[0].kind == "pr"
    assert links.closing_commits == ["a" * 40]
    assert len(recorder.requests) == 2


def test_pulls_for_commit_returns_pull_requests_of_the_same_repository():
    def handler(request):
        assert request.url.path == f"/repos/{REPO}/commits/abc1234/pulls"
        return httpx.Response(200, json=[
            {"number": 79, "title": "Fix", "state": "closed", "merged_at": "2026-12-21T15:28:30Z",
             "html_url": f"https://github.com/{REPO}/pull/79", "base": {"repo": {"full_name": REPO}}},
            {"number": 5, "title": "Fork", "state": "open", "base": {"repo": {"full_name": "other/repo"}}},
        ])

    reader, _ = make_reader(handler)
    pulls = reader.pulls_for_commit(REPO, "abc1234")
    assert [(p.number, p.kind, p.merged_at is not None) for p in pulls] == [(79, "pr", True)]


@pytest.mark.parametrize("sha", ["", "xyz", "abc12", "a" * 41, "abc1234/../x"])
def test_pulls_for_commit_rejects_invalid_shas_before_any_request(sha):
    reader, recorder = make_reader(lambda request: httpx.Response(200, json=[]))
    with pytest.raises(GitHubError) as info:
        reader.pulls_for_commit(REPO, sha)
    assert info.value.code == "INVALID_INPUT" and recorder.requests == []


def test_get_item_reads_issues_and_pull_requests():
    reader, _ = make_reader(lambda request: httpx.Response(200, json=search_item(12, pull_request={"merged_at": None})))
    item = reader.get_item(REPO, 12)
    assert (item.number, item.kind, item.merged_at) == (12, "pr", None)


def test_evidence_methods_only_send_get_requests():
    def handler(request):
        if request.url.path.endswith("/timeline") or "/commits/" in request.url.path:
            return httpx.Response(200, json=[])
        if request.url.path == "/search/issues":
            return httpx.Response(200, json={"items": []})
        return httpx.Response(200, json=search_item(1))

    reader, recorder = make_reader(handler, sleep=lambda s: None)
    reader.search_issues(REPO, f"repo:{REPO} is:issue (pause)")
    reader.issue_timeline(REPO, 1)
    reader.pulls_for_commit(REPO, "abc1234")
    reader.get_item(REPO, 1)
    assert {request.method for request in recorder.requests} == {"GET"}


def test_token_info_reports_type_and_scopes_without_the_token():
    token = "ghp_" + "f" * 36

    def handler(request):
        assert request.method == "GET" and request.url.path == "/user"
        return httpx.Response(200, json={"login": "octocat"}, headers={"x-oauth-scopes": "read:project, repo"})

    reader, _ = make_reader(handler, token=token)
    info = reader.token_info()
    assert (info.configured, info.kind, info.scopes, info.login) == (True, "classic", ["read:project", "repo"], "octocat")
    assert token not in info.model_dump_json()
    anonymous, recorder = make_reader(handler)
    assert anonymous.token_info().configured is False and recorder.requests == []
    no_header, _ = make_reader(lambda request: httpx.Response(200, json={"login": "app"}), token="github_pat_" + "g" * 30)
    assert no_header.token_info().scopes is None


# ---------------------------------------------------------------- Approval Gate: Issue comments


def raw_comment(comment_id: int, body: str = "/approve abc123def456", *, login="yesithv", user_type="User",
                created="2026-12-25T10:00:00Z", updated=None):
    return {"id": comment_id, "html_url": f"https://github.com/{REPO}/issues/84#issuecomment-{comment_id}",
            "body": body, "user": {"login": login, "type": user_type} if login else None,
            "created_at": created, "updated_at": updated or created}


def test_issue_comments_are_read_with_get_only_across_pages():
    def handler(request):
        assert request.url.path == f"/repos/{REPO}/issues/84/comments"
        page = int(request.url.params["page"])
        link = f'<https://api.github.com/repos/{REPO}/issues/84/comments?page={page + 1}>; rel="next"' if page < 3 else ""
        return httpx.Response(200, json=[raw_comment(page * 10)], headers={"link": link})

    reader, recorder = make_reader(handler)
    comments = reader.list_issue_comments(REPO, 84)

    assert [comment.id for comment in comments] == [10, 20, 30]
    assert {request.method for request in recorder.requests} == {"GET"}
    assert [request.url.params["per_page"] for request in recorder.requests] == ["100"] * 3
    first = comments[0]
    assert (first.author_login, first.author_type, first.body, first.edited) == ("yesithv", "User",
                                                                                "/approve abc123def456", False)


def test_issue_comments_keep_edits_and_missing_authors_visible():
    reader, _ = make_reader(lambda request: httpx.Response(200, json=[
        raw_comment(1, updated="2026-12-25T10:05:00Z"), raw_comment(2, login=None)]))
    edited, ghost = reader.list_issue_comments(REPO, 84)
    assert edited.edited and (ghost.author_login, ghost.author_type) == (None, None)


def test_issue_comments_fail_closed_when_more_pages_exist_than_are_read():
    reader, recorder = make_reader(lambda request: httpx.Response(
        200, json=[raw_comment(1)], headers={"link": '<https://x>; rel="next"'}))
    with pytest.raises(GitHubError) as error:
        reader.list_issue_comments(REPO, 84)
    assert error.value.code == "APPROVAL_COMMENTS_INCOMPLETE"
    assert len(recorder.requests) == 10


@pytest.mark.parametrize("payload", [[{"id": 1}], [raw_comment(1, created=None)], ["not a comment"], {}])
def test_malformed_issue_comments_fail_the_check(payload):
    reader, _ = make_reader(lambda request: httpx.Response(200, json=payload))
    with pytest.raises(GitHubError):
        reader.list_issue_comments(REPO, 84)
