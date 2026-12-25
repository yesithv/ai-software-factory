"""Read-only GitHub GraphQL adapter (closing references and GitHub Project status).

GraphQL needs POST, so it gets its own client instead of loosening the GET/HEAD-only REST adapter.
Three independent guards run before anything reaches the network:

1. Allowlist (primary guard): callers pass the *name* of a query document defined in this module and
   typed variables. No query text is ever built from user input or model output.
2. Parser: every document is parsed with graphql-core; a document with any mutation or subscription
   operation (or anything other than queries and fragments) is rejected.
3. Transport hook: the HTTP client only sends `POST /graphql` requests whose body is an allowlisted,
   read-only document.
"""

from __future__ import annotations

import json
import re
import ssl
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

import graphql
import httpx

from ..domain.errors import GitHubError, ReadOnlyViolation
from ..logging_setup import get_logger
from ..schemas.evidence import GitHubItem
from ..schemas.project_status import ProjectBoard, ProjectFieldInfo, ProjectInfo, ProjectItemStatus
from .tls import build_ssl_context, is_certificate_error

log = get_logger("github.graphql")

GRAPHQL_PATH = "/graphql"
USER_AGENT = "ai-software-factory/0.2 (read-only)"
MAX_PROJECT_PAGES = 10

_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_CURSOR_RE = re.compile(r"^[A-Za-z0-9+/=_-]{1,300}$")

_FIELD_VALUE_FRAGMENT = """
fragment FieldValue on ProjectV2ItemFieldValue {
  ... on ProjectV2ItemFieldSingleSelectValue { name }
  ... on ProjectV2ItemFieldTextValue { text }
}"""

CLOSING_REFERENCES = """
query ClosingReferences($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      closedByPullRequestsReferences(first: 20, includeClosedPrs: true) {
        nodes { number title body state mergedAt closedAt url repository { nameWithOwner } }
      }
    }
  }
}"""

ISSUE_PROJECT_ITEMS = """
query IssueProjectItems($owner: String!, $name: String!, $number: Int!, $statusField: String!,
                        $approvalTypeField: String!, $approvalDecisionField: String!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      projectItems(first: 20, includeArchived: false) {
        nodes {
          isArchived
          project { number title url owner { ... on User { login } ... on Organization { login } } }
          status: fieldValueByName(name: $statusField) { ...FieldValue }
          approvalType: fieldValueByName(name: $approvalTypeField) { ...FieldValue }
          approvalDecision: fieldValueByName(name: $approvalDecisionField) { ...FieldValue }
        }
      }
    }
  }
}""" + _FIELD_VALUE_FRAGMENT

_PROJECT_ITEMS_BODY = """
    projectV2(number: $number) {
      number title url
      items(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          isArchived
          content { ... on Issue { number repository { nameWithOwner } } }
          status: fieldValueByName(name: $statusField) { ...FieldValue }
          approvalType: fieldValueByName(name: $approvalTypeField) { ...FieldValue }
          approvalDecision: fieldValueByName(name: $approvalDecisionField) { ...FieldValue }
        }
      }
    }"""
_PROJECT_ITEMS_VARIABLES = ("$login: String!, $number: Int!, $cursor: String, $statusField: String!, "
                            "$approvalTypeField: String!, $approvalDecisionField: String!")
USER_PROJECT_ITEMS = (f"\nquery UserProjectItems({_PROJECT_ITEMS_VARIABLES}) {{\n  user(login: $login) {{"
                      f"{_PROJECT_ITEMS_BODY}\n  }}\n}}" + _FIELD_VALUE_FRAGMENT)
ORGANIZATION_PROJECT_ITEMS = (f"\nquery OrganizationProjectItems({_PROJECT_ITEMS_VARIABLES}) {{\n"
                              f"  organization(login: $login) {{{_PROJECT_ITEMS_BODY}\n  }}\n}}" + _FIELD_VALUE_FRAGMENT)

_PROJECT_FIELDS_BODY = """
    projectV2(number: $number) {
      number title url closed
      fields(first: 50) { nodes { ... on ProjectV2FieldCommon { name dataType } } }
    }"""
USER_PROJECT_FIELDS = ("\nquery UserProjectFields($login: String!, $number: Int!) {\n  user(login: $login) {"
                       + _PROJECT_FIELDS_BODY + "\n  }\n}")
ORGANIZATION_PROJECT_FIELDS = ("\nquery OrganizationProjectFields($login: String!, $number: Int!) {\n"
                               "  organization(login: $login) {" + _PROJECT_FIELDS_BODY + "\n  }\n}")


# ------------------------------------------------------------------------------------- guards


def _login(value: Any) -> bool:
    return isinstance(value, str) and bool(_LOGIN_RE.match(value))


def _repo_name(value: Any) -> bool:
    return isinstance(value, str) and bool(_REPO_NAME_RE.match(value)) and value not in {".", ".."}


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 2**31 - 1


def _field_name(value: Any) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 100 and not any(ord(ch) < 32 for ch in value)


def _cursor(value: Any) -> bool:
    return value is None or (isinstance(value, str) and bool(_CURSOR_RE.match(value)))


@dataclass(frozen=True)
class AllowedQuery:
    document: str
    variables: Mapping[str, Callable[[Any], bool]] = field(default_factory=dict)
    optional: frozenset[str] = frozenset()


_PROJECT_FIELD_VARIABLES = {"statusField": _field_name, "approvalTypeField": _field_name,
                            "approvalDecisionField": _field_name}

ALLOWED_QUERIES: dict[str, AllowedQuery] = {
    "closing_references": AllowedQuery(CLOSING_REFERENCES,
                                       {"owner": _login, "name": _repo_name, "number": _positive_int}),
    "issue_project_items": AllowedQuery(ISSUE_PROJECT_ITEMS, {"owner": _login, "name": _repo_name,
                                                              "number": _positive_int, **_PROJECT_FIELD_VARIABLES}),
    "user_project_items": AllowedQuery(USER_PROJECT_ITEMS, {"login": _login, "number": _positive_int,
                                                            "cursor": _cursor, **_PROJECT_FIELD_VARIABLES},
                                       optional=frozenset({"cursor"})),
    "organization_project_items": AllowedQuery(ORGANIZATION_PROJECT_ITEMS,
                                               {"login": _login, "number": _positive_int, "cursor": _cursor,
                                                **_PROJECT_FIELD_VARIABLES}, optional=frozenset({"cursor"})),
    "user_project_fields": AllowedQuery(USER_PROJECT_FIELDS, {"login": _login, "number": _positive_int}),
    "organization_project_fields": AllowedQuery(ORGANIZATION_PROJECT_FIELDS,
                                                {"login": _login, "number": _positive_int}),
}


def assert_read_only_document(document: str) -> None:
    """Reject any GraphQL document that is not made only of query operations (and fragments)."""
    try:
        parsed = graphql.parse(document)
    except graphql.GraphQLError as exc:
        raise ReadOnlyViolation(f"Blocked GraphQL document that could not be parsed: {exc.message}") from exc
    operations = 0
    for definition in parsed.definitions:
        if isinstance(definition, graphql.OperationDefinitionNode):
            if definition.operation != graphql.OperationType.QUERY:
                raise ReadOnlyViolation(
                    f"Blocked GraphQL {definition.operation.value}: the Factory only sends read-only queries.")
            operations += 1
        elif not isinstance(definition, graphql.FragmentDefinitionNode):
            raise ReadOnlyViolation("Blocked GraphQL document: only query operations and fragments are allowed.")
    if operations == 0:
        raise ReadOnlyViolation("Blocked GraphQL document without a query operation.")


def _allowlisted_documents() -> frozenset[str]:
    return frozenset(query.document for query in ALLOWED_QUERIES.values())


def _enforce_allowlisted_request(request: httpx.Request) -> None:
    if request.method.upper() != "POST" or request.url.path != GRAPHQL_PATH:
        raise ReadOnlyViolation(f"Blocked GitHub GraphQL client request {request.method} {request.url.path}.")
    try:
        document = json.loads(request.content or b"{}").get("query")
    except (ValueError, AttributeError) as exc:
        raise ReadOnlyViolation("Blocked GraphQL request with an unreadable body.") from exc
    if document not in _allowlisted_documents():
        raise ReadOnlyViolation("Blocked GraphQL request: the document is not in the Factory's allowlist.")
    assert_read_only_document(document)


def validate_variables(query: AllowedQuery, variables: Mapping[str, Any]) -> dict[str, Any]:
    unknown = set(variables) - set(query.variables)
    if unknown:
        raise GitHubError(f"Unexpected GraphQL variables: {', '.join(sorted(unknown))}.", code="INVALID_INPUT")
    clean: dict[str, Any] = {}
    for name, check in query.variables.items():
        if name not in variables and name not in query.optional:
            raise GitHubError(f"Missing GraphQL variable {name!r}.", code="INVALID_INPUT")
        value = variables.get(name)
        if not check(value):
            raise GitHubError(f"Invalid value for GraphQL variable {name!r}.", code="INVALID_INPUT")
        clean[name] = value
    return clean


for _name, _query in ALLOWED_QUERIES.items():  # fail at import time if a document is not read-only
    assert_read_only_document(_query.document)


# ------------------------------------------------------------------------------------- reader


def _field_value(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    text = value.get("name") if value.get("name") is not None else value.get("text")
    return str(text) if text is not None else None


def _item_status(node: dict[str, Any], project: dict[str, Any]) -> ProjectItemStatus:
    content = node.get("content") or {}
    owner = (project.get("owner") or {}).get("login")
    return ProjectItemStatus(
        project_number=int(project.get("number") or 0),
        project_title=str(project.get("title") or ""),
        project_url=str(project.get("url") or ""),
        owner_login=owner,
        repository=(content.get("repository") or {}).get("nameWithOwner"),
        issue_number=content.get("number"),
        status=_field_value(node.get("status")),
        approval_type=_field_value(node.get("approvalType")),
        approval_decision=_field_value(node.get("approvalDecision")),
        archived=bool(node.get("isArchived")),
    )


class GitHubGraphQLReader:
    provider_name = "github-graphql"

    def __init__(
        self,
        *,
        token: str | None,
        api_url: str = "https://api.github.com",
        timeout_s: float = 15.0,
        transport: httpx.BaseTransport | None = None,
        verify: ssl.SSLContext | bool | None = None,
    ) -> None:
        headers = {"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._has_token = bool(token)
        self._timeout_s = timeout_s
        self._client = httpx.Client(
            base_url=api_url,
            headers=headers,
            timeout=timeout_s,
            transport=transport,
            verify=build_ssl_context() if verify is None else verify,
            follow_redirects=False,
            event_hooks={"request": [_enforce_allowlisted_request]},
        )

    @property
    def has_token(self) -> bool:
        return self._has_token

    def close(self) -> None:
        self._client.close()

    # ------------------------------------------------------------------ public API

    def execute(self, name: str, variables: Mapping[str, Any]) -> dict[str, Any]:
        """Run an allowlisted query by name. Raises before any network call if a guard fails."""
        query = ALLOWED_QUERIES.get(name)
        if query is None:
            raise ReadOnlyViolation(f"Blocked GraphQL query {name!r}: it is not in the Factory's allowlist.")
        assert_read_only_document(query.document)
        clean = validate_variables(query, variables)
        if not self._has_token:
            raise GitHubError("GitHub GraphQL requires a token.", code="GITHUB_TOKEN_REQUIRED")
        try:
            response = self._client.post(GRAPHQL_PATH, json={"query": query.document, "variables": clean})
        except httpx.TimeoutException as exc:
            raise GitHubError(f"GitHub did not respond within {self._timeout_s:g} seconds.",
                              code="GITHUB_UNAVAILABLE") from exc
        except httpx.HTTPError as exc:
            if is_certificate_error(exc):
                raise GitHubError("The TLS certificate presented for GitHub could not be verified. Set "
                                  "FACTORY_CA_BUNDLE if your network inspects HTTPS traffic.",
                                  code="GITHUB_UNAVAILABLE", detail=str(exc)[:300]) from exc
            raise GitHubError(f"Could not connect to GitHub ({exc.__class__.__name__}).",
                              code="GITHUB_UNAVAILABLE") from exc
        return self._data(response)

    def closing_references(self, repository: str, number: int) -> list[GitHubItem]:
        """Pull requests GitHub links to the Issue as closing it (closing keywords or manual links)."""
        owner, name = repository.split("/", 1)
        data = self.execute("closing_references", {"owner": owner, "name": name, "number": number})
        issue = ((data.get("repository") or {}).get("issue") or {})
        nodes = ((issue.get("closedByPullRequestsReferences") or {}).get("nodes") or [])
        items = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            if ((node.get("repository") or {}).get("nameWithOwner") or "").lower() != repository.lower():
                continue
            state = str(node.get("state") or "").upper()
            items.append(GitHubItem(
                repository=repository, number=int(node["number"]), kind="pr", title=str(node.get("title") or ""),
                body=str(node.get("body") or ""), state="open" if state == "OPEN" else "closed",
                merged_at=node.get("mergedAt"), closed_at=node.get("closedAt"),
                url=str(node.get("url") or f"https://github.com/{repository}/pull/{node['number']}"),
            ))
        return items

    def issue_project_items(self, repository: str, number: int, board: ProjectBoard) -> list[ProjectItemStatus]:
        owner, name = repository.split("/", 1)
        data = self.execute("issue_project_items", {
            "owner": owner, "name": name, "number": number, "statusField": board.status_field,
            "approvalTypeField": board.approval_type_field, "approvalDecisionField": board.approval_decision_field,
        })
        issue = ((data.get("repository") or {}).get("issue") or {})
        nodes = ((issue.get("projectItems") or {}).get("nodes") or [])
        statuses = []
        for node in nodes:
            if isinstance(node, dict) and isinstance(node.get("project"), dict):
                status = _item_status(node, node["project"])
                statuses.append(status.model_copy(update={"repository": repository, "issue_number": number}))
        return statuses

    def project_items(self, board: ProjectBoard) -> list[ProjectItemStatus]:
        """Every Issue item of the Project with its field values (paged, at most MAX_PROJECT_PAGES pages)."""
        name = "user_project_items" if board.owner_type == "user" else "organization_project_items"
        owner_key = "user" if board.owner_type == "user" else "organization"
        cursor: str | None = None
        statuses: list[ProjectItemStatus] = []
        for _ in range(MAX_PROJECT_PAGES):
            data = self.execute(name, {
                "login": board.owner_login, "number": board.number, "cursor": cursor,
                "statusField": board.status_field, "approvalTypeField": board.approval_type_field,
                "approvalDecisionField": board.approval_decision_field,
            })
            project = ((data.get(owner_key) or {}).get("projectV2"))
            if not isinstance(project, dict):
                raise GitHubError(f"GitHub could not find Project {board.number} of {board.owner_login}.",
                                  code="GITHUB_NOT_FOUND")
            items = project.get("items") or {}
            for node in items.get("nodes") or []:
                if isinstance(node, dict) and (node.get("content") or {}).get("number"):
                    statuses.append(_item_status(node, {**project, "owner": {"login": board.owner_login}}))
            page = items.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                break
            cursor = page.get("endCursor")
        return statuses

    def project_fields(self, board: ProjectBoard) -> ProjectInfo:
        name = "user_project_fields" if board.owner_type == "user" else "organization_project_fields"
        owner_key = "user" if board.owner_type == "user" else "organization"
        data = self.execute(name, {"login": board.owner_login, "number": board.number})
        project = ((data.get(owner_key) or {}).get("projectV2"))
        if not isinstance(project, dict):
            raise GitHubError(f"GitHub could not find Project {board.number} of {board.owner_login}.",
                              code="GITHUB_NOT_FOUND")
        fields = [ProjectFieldInfo(name=str(node["name"]), data_type=str(node.get("dataType") or ""))
                  for node in ((project.get("fields") or {}).get("nodes") or [])
                  if isinstance(node, dict) and node.get("name")]
        return ProjectInfo(number=int(project.get("number") or board.number), title=str(project.get("title") or ""),
                           url=str(project.get("url") or board.url), closed=bool(project.get("closed")),
                           fields=fields)

    # ------------------------------------------------------------------ internals

    def _data(self, response: httpx.Response) -> dict[str, Any]:
        status = response.status_code
        try:
            payload = response.json()
        except ValueError:
            payload = None
        message = str((payload or {}).get("message", ""))[:300] if isinstance(payload, dict) else ""
        detail = f"HTTP {status}" + (f": {message}" if message else "")
        if status == 401:
            raise GitHubError("GitHub rejected the configured token (it may be invalid or expired).",
                              code="GITHUB_AUTH_REQUIRED", detail=detail)
        if status == 429 or (status == 403 and ("rate limit" in message.lower()
                                                or response.headers.get("x-ratelimit-remaining") == "0")):
            raise GitHubError("GitHub rate limit exceeded.", code="GITHUB_RATE_LIMITED", detail=detail)
        if status == 403:
            raise GitHubError("GitHub denied the GraphQL request.", code="GITHUB_FORBIDDEN", detail=detail)
        if status != 200 or not isinstance(payload, dict):
            raise GitHubError(f"GitHub returned an unexpected GraphQL response (HTTP {status}).",
                              code="GITHUB_UNAVAILABLE", detail=detail)
        errors = payload.get("errors") or []
        if errors:
            first = errors[0] if isinstance(errors[0], dict) else {}
            kind = str(first.get("type") or "")
            text = str(first.get("message") or "GitHub returned a GraphQL error.")[:300]
            if kind == "INSUFFICIENT_SCOPES":
                raise GitHubError("The GitHub token cannot read GitHub Projects (the read:project scope is missing).",
                                  code="GITHUB_SCOPE_MISSING", detail=text)
            if kind == "NOT_FOUND":
                raise GitHubError(f"GitHub could not find the requested item: {text}", code="GITHUB_NOT_FOUND",
                                  detail=text)
            if kind in {"RATE_LIMITED", "RATE_LIMIT"}:
                raise GitHubError("GitHub rate limit exceeded.", code="GITHUB_RATE_LIMITED", detail=text)
            if kind == "FORBIDDEN":
                raise GitHubError("GitHub denied access to the requested data.", code="GITHUB_FORBIDDEN", detail=text)
            raise GitHubError(f"GitHub returned a GraphQL error: {text}", code="GITHUB_UNAVAILABLE", detail=text)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise GitHubError("GitHub returned a GraphQL response without data.", code="GITHUB_UNAVAILABLE")
        return data
