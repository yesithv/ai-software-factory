"""GitHubGraphQLReader: allowlist, parser and transport guards (all before the network), parsing and errors."""

from __future__ import annotations

import json

import httpx
import pytest

from app.adapters import github_graphql as gql
from app.adapters.github_graphql import GitHubGraphQLReader, assert_read_only_document
from app.domain.errors import GitHubError, ReadOnlyViolation
from app.schemas.project_status import ProjectBoard

REPO = "octo/demo"
TOKEN = "ghp_" + "e" * 36
BOARD = ProjectBoard(owner_type="user", owner_login="octo", number=2)


class Recorder:
    def __init__(self, handler):
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request):
        self.requests.append(request)
        return self.handler(request)


def make_reader(handler=None, *, token=TOKEN):
    recorder = Recorder(handler or (lambda request: httpx.Response(200, json={"data": {}})))
    return GitHubGraphQLReader(token=token, transport=httpx.MockTransport(recorder)), recorder


# ---------------------------------------------------------------- guard 1: allowlist (primary)


def test_only_allowlisted_query_names_can_be_executed():
    reader, recorder = make_reader()
    with pytest.raises(ReadOnlyViolation, match="not in the Factory's allowlist"):
        reader.execute("viewer_login", {})
    assert recorder.requests == []


def test_every_allowlisted_document_is_a_read_only_query():
    for query in gql.ALLOWED_QUERIES.values():
        assert_read_only_document(query.document)
        assert "mutation" not in query.document.lower() and "subscription" not in query.document.lower()


@pytest.mark.parametrize("variables", [
    {"owner": "../x", "name": "demo", "number": 1},
    {"owner": "octo", "name": "demo", "number": 0},
    {"owner": "octo", "name": "demo", "number": True},
    {"owner": "octo", "name": "demo"},
    {"owner": "octo", "name": "demo", "number": 1, "extra": "x"},
    {"owner": "octo", "name": "..", "number": 1},
])
def test_variables_are_typed_and_validated_before_any_request(variables):
    reader, recorder = make_reader()
    with pytest.raises(GitHubError) as info:
        reader.execute("closing_references", variables)
    assert info.value.code == "INVALID_INPUT" and recorder.requests == []


def test_field_names_with_control_characters_are_rejected():
    reader, recorder = make_reader()
    with pytest.raises(GitHubError):
        reader.issue_project_items(REPO, 1, BOARD.model_copy(update={"status_field": "Status\n} mutation {"}))
    assert recorder.requests == []


def test_no_token_means_no_graphql_request():
    reader, recorder = make_reader(token=None)
    with pytest.raises(GitHubError) as info:
        reader.closing_references(REPO, 1)
    assert info.value.code == "GITHUB_TOKEN_REQUIRED" and recorder.requests == []


# ---------------------------------------------------------------- guard 2: parser (extra check)


@pytest.mark.parametrize("document", [
    "mutation { closeIssue(input: {issueId: \"I_1\"}) { clientMutationId } }",
    "subscription { issueChanged { id } }",
    "query Q { viewer { login } } mutation M { addComment(input: {}) { clientMutationId } }",
    "fragment F on User { login }",
    "type Query { x: Int }",
    "query { unbalanced ",
])
def test_parser_rejects_anything_but_queries(document):
    with pytest.raises(ReadOnlyViolation):
        assert_read_only_document(document)


def test_parser_blocks_a_mutation_even_if_it_were_added_to_the_allowlist(monkeypatch):
    mutation = "mutation Close($id: ID!) { closeIssue(input: {issueId: $id}) { clientMutationId } }"
    monkeypatch.setitem(gql.ALLOWED_QUERIES, "close_issue", gql.AllowedQuery(mutation, {"id": lambda v: True}))
    reader, recorder = make_reader()
    with pytest.raises(ReadOnlyViolation, match="mutation"):
        reader.execute("close_issue", {"id": "I_1"})
    assert recorder.requests == []


# ---------------------------------------------------------------- guard 3: transport hook


@pytest.mark.parametrize("call", [
    lambda client: client.post("/graphql", json={"query": "query { viewer { login } }"}),
    lambda client: client.post("/graphql", json={"query": "mutation { addStar(input: {}) { clientMutationId } }"}),
    lambda client: client.post("/repos/octo/demo/issues/1/comments", json={"body": "x"}),
    lambda client: client.get("/graphql"),
    lambda client: client.post("/graphql", content=b"not json"),
])
def test_http_client_refuses_non_allowlisted_requests(call):
    reader, recorder = make_reader()
    with pytest.raises(ReadOnlyViolation):
        call(reader._client)
    assert recorder.requests == []


def test_requests_are_posts_of_allowlisted_documents_with_typed_variables():
    def handler(request):
        body = json.loads(request.content)
        assert request.method == "POST" and request.url.path == "/graphql"
        assert body["query"] == gql.CLOSING_REFERENCES
        assert body["variables"] == {"owner": "octo", "name": "demo", "number": 78}
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        return httpx.Response(200, json={"data": {"repository": {"issue": {"closedByPullRequestsReferences": {"nodes": [
            {"number": 79, "title": "Fix", "body": "Fixes #78", "state": "MERGED", "mergedAt": "2026-12-21T15:28:30Z",
             "closedAt": "2026-12-21T15:28:30Z", "url": f"https://github.com/{REPO}/pull/79",
             "repository": {"nameWithOwner": REPO}},
            {"number": 5, "title": "Other repo", "state": "OPEN", "repository": {"nameWithOwner": "other/repo"}},
        ]}}}}})

    reader, recorder = make_reader(handler)
    items = reader.closing_references(REPO, 78)
    assert [(i.number, i.kind, i.state, i.merged_at is not None) for i in items] == [(79, "pr", "closed", True)]
    assert len(recorder.requests) == 1


def test_empty_closing_references_are_an_empty_list():
    reader, _ = make_reader(lambda r: httpx.Response(200, json={"data": {"repository": {"issue": {
        "closedByPullRequestsReferences": {"nodes": []}}}}}))
    assert reader.closing_references(REPO, 1) == []


# ---------------------------------------------------------------- project data and errors


def project_node(number, status, *, repo=REPO, archived=False):
    return {"isArchived": archived, "content": {"number": number, "repository": {"nameWithOwner": repo}},
            "status": {"name": status}, "approvalType": {"name": "Development"}, "approvalDecision": None}


def test_project_items_are_paged_and_parsed():
    pages = [
        {"data": {"user": {"projectV2": {"number": 2, "title": "Board", "url": BOARD.url, "items": {
            "pageInfo": {"hasNextPage": True, "endCursor": "Y3Vyc29y"}, "nodes": [project_node(1, "Backlog"), {}]}}}}},
        {"data": {"user": {"projectV2": {"number": 2, "title": "Board", "url": BOARD.url, "items": {
            "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [project_node(2, "Done")]}}}}},
    ]
    cursors = []

    def handler(request):
        cursors.append(json.loads(request.content)["variables"]["cursor"])
        return httpx.Response(200, json=pages.pop(0))

    reader, _ = make_reader(handler)
    items = reader.project_items(BOARD)
    assert [(i.issue_number, i.status, i.approval_type, i.approval_decision) for i in items] == [
        (1, "Backlog", "Development", None), (2, "Done", "Development", None)]
    assert cursors == [None, "Y3Vyc29y"]


def test_issue_project_items_and_project_fields():
    def handler(request):
        query = json.loads(request.content)["query"]
        if query == gql.ISSUE_PROJECT_ITEMS:
            return httpx.Response(200, json={"data": {"repository": {"issue": {"projectItems": {"nodes": [{
                "isArchived": False, "project": {"number": 2, "title": "Board", "url": BOARD.url, "owner": {"login": "octo"}},
                "status": {"name": "Needs Approval"}, "approvalType": {"name": "Development"},
                "approvalDecision": {"name": "Pending"}}]}}}}})
        return httpx.Response(200, json={"data": {"organization": {"projectV2": {"number": 3, "title": "Org board",
            "url": "https://github.com/orgs/octo/projects/3", "closed": False,
            "fields": {"nodes": [{"name": "Status", "dataType": "SINGLE_SELECT"}, {}]}}}}})

    reader, _ = make_reader(handler)
    [item] = reader.issue_project_items(REPO, 7, BOARD)
    assert (item.project_number, item.owner_login, item.status, item.approval_decision, item.issue_number) == (
        2, "octo", "Needs Approval", "Pending", 7)
    info = reader.project_fields(ProjectBoard(owner_type="organization", owner_login="octo", number=3))
    assert info.title == "Org board" and [f.name for f in info.fields] == ["Status"]


@pytest.mark.parametrize("status, payload, code", [
    (200, {"errors": [{"type": "INSUFFICIENT_SCOPES", "message": "needs read:project"}]}, "GITHUB_SCOPE_MISSING"),
    (200, {"errors": [{"type": "NOT_FOUND", "message": "Could not resolve"}]}, "GITHUB_NOT_FOUND"),
    (200, {"errors": [{"type": "RATE_LIMITED", "message": "slow down"}]}, "GITHUB_RATE_LIMITED"),
    (200, {"data": None}, "GITHUB_UNAVAILABLE"),
    (401, {"message": "Bad credentials"}, "GITHUB_AUTH_REQUIRED"),
    (403, {"message": "API rate limit exceeded"}, "GITHUB_RATE_LIMITED"),
    (502, {"message": "Bad gateway"}, "GITHUB_UNAVAILABLE"),
])
def test_errors_map_to_actionable_codes_without_the_token(status, payload, code):
    reader, _ = make_reader(lambda request: httpx.Response(status, json=payload))
    with pytest.raises(GitHubError) as info:
        reader.project_fields(BOARD)
    assert info.value.code == code and info.value.info.guidance
    assert TOKEN not in info.value.message and TOKEN not in (info.value.detail or "")


def test_missing_project_is_reported():
    reader, _ = make_reader(lambda request: httpx.Response(200, json={"data": {"user": {"projectV2": None}}}))
    with pytest.raises(GitHubError) as info:
        reader.project_items(BOARD)
    assert info.value.code == "GITHUB_NOT_FOUND"
