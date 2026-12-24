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
