"""Project status (Slice 6, Part C): configuration, token scopes, messages, caching and Settings test."""

from __future__ import annotations

import pytest

from app.domain.errors import GitHubError
from app.schemas.project import ProjectConfig
from app.schemas.project_status import UNAVAILABLE_MESSAGE, TokenInfo, parse_project_url, token_kind
from app.services.project_status_service import ProjectStatusService, assess_token
from tests.conftest import FakeGitHubReader, FakeProjectReader

BOARD_URL = "https://github.com/users/octo/projects/2"
PROJECT = ProjectConfig(slug="demo", name="Demo", repository="octo/demo", github_project_url=BOARD_URL)
VALUES = {"status": "Needs Approval", "approval_type": "Development", "approval_decision": "Pending"}


def service(*, scopes=("read:project",), items=None, configured=True, clock=None):
    github = FakeGitHubReader(auth_mode="token" if configured else "anonymous")
    if configured:
        github.token = TokenInfo(configured=True, kind="classic", scopes=list(scopes) if scopes is not None else None)
    graphql = FakeProjectReader(items if items is not None else {84: VALUES})
    kwargs = {"clock": clock} if clock else {}
    return ProjectStatusService(github, graphql if configured else None, **kwargs), github, graphql


@pytest.mark.parametrize("url, expected", [
    ("https://github.com/users/yesithv/projects/2", ("user", "yesithv", 2)),
    ("https://github.com/orgs/octo-org/projects/15/views/3", ("organization", "octo-org", 15)),
    ("https://github.com/yesithv/lego-custom-character", None),
    ("http://github.com/users/yesithv/projects/2", None),
    ("https://github.com/users/yesithv/projects/abc", None),
    (None, None),
])
def test_project_url_gives_owner_type_login_and_number(url, expected):
    assert parse_project_url(url) == expected


def test_project_config_exposes_the_board_with_configurable_field_names():
    board = PROJECT.model_copy(update={"project_status_field": "Stage"}).board
    assert (board.owner_type, board.owner_login, board.number, board.status_field) == ("user", "octo", 2, "Stage")
    assert board.url == BOARD_URL
    assert ProjectConfig(slug="x", name="X", repository="octo/x").board is None
    with pytest.raises(ValueError):
        ProjectConfig(slug="x", name="X", repository="octo/x", project_status_field="Sta\ttus")


def test_token_kind_comes_from_the_prefix_only():
    assert [token_kind(t) for t in (None, "ghp_x", "github_pat_x", "gho_x", "ghs_x", "abc")] == [
        "none", "classic", "fine_grained", "oauth", "app", "unknown"]


def test_token_scopes_decide_project_access_and_warn_about_write_scopes():
    assert assess_token(TokenInfo(configured=False)).message == UNAVAILABLE_MESSAGE
    read_only = assess_token(TokenInfo(configured=True, kind="classic", scopes=["read:project"]))
    assert read_only.can_read_projects is True and read_only.warning is None
    broad = assess_token(TokenInfo(configured=True, kind="classic", scopes=["repo", "project", "read:org"]))
    assert broad.can_read_projects is True and broad.write_scopes == ["project", "repo"]
    assert "write-capable scopes (project, repo)" in broad.warning and "never writes" in broad.warning
    missing = assess_token(TokenInfo(configured=True, kind="classic", scopes=["public_repo"]))
    assert missing.can_read_projects is False and missing.message == UNAVAILABLE_MESSAGE and missing.warning
    unknown = assess_token(TokenInfo(configured=True, kind="fine_grained", scopes=None))
    assert unknown.can_read_projects is None and "Fine-grained tokens cannot read Projects" in unknown.message


def test_issue_status_shows_the_field_values():
    svc, _, graphql = service()
    view = svc.issue_status(PROJECT, 84)
    assert (view.state, view.status, view.approval_type, view.approval_decision) == (
        "ok", "Needs Approval", "Development", "Pending")
    assert view.board_url == BOARD_URL and view.project_title == "Demo board"


def test_issue_not_in_the_project():
    svc, _, _ = service()
    view = svc.issue_status(PROJECT, 86)
    assert (view.state, view.message) == ("not_in_project", "Not in project")


def test_without_a_token_or_scope_project_status_is_unavailable_and_github_is_not_asked():
    for svc, graphql in ((service(configured=False)[0], None), service(scopes=["public_repo"])[::2]):
        view = svc.issue_status(PROJECT, 84)
        assert (view.state, view.message) == ("unavailable", UNAVAILABLE_MESSAGE)
        assert svc.list_statuses(PROJECT).for_issue(84).message == UNAVAILABLE_MESSAGE
        if graphql is not None:
            assert graphql.calls == []


def test_missing_scope_reported_by_graphql_is_shown_as_unavailable():
    svc, _, graphql = service(scopes=None)  # token type without reported scopes: GitHub decides
    graphql.error = GitHubError("no read:project", code="GITHUB_SCOPE_MISSING")
    assert svc.issue_status(PROJECT, 84).message == UNAVAILABLE_MESSAGE
    graphql.error = GitHubError("GitHub is down.", code="GITHUB_UNAVAILABLE")
    view = svc.issue_status(PROJECT, 85)
    assert view.state == "error" and view.message == "Project status could not be read: GitHub is down."


def test_project_not_configured():
    svc, _, _ = service()
    view = svc.issue_status(ProjectConfig(slug="x", name="X", repository="octo/demo"), 84)
    assert view.state == "not_configured" and "Add the Project URL in Settings" in view.message


def test_project_data_is_cached_for_five_minutes():
    now = [0.0]
    svc, github, graphql = service(clock=lambda: now[0])
    svc.issue_status(PROJECT, 84)
    svc.issue_status(PROJECT, 84)
    svc.list_statuses(PROJECT)
    svc.list_statuses(PROJECT)
    assert graphql.calls == [("issue", "octo/demo", 84), ("list", 2)]
    assert github.calls.count(("token_info",)) == 1
    now[0] += 301
    svc.issue_status(PROJECT, 84)
    assert len(graphql.calls) == 3 and github.calls.count(("token_info",)) == 2


def test_list_statuses_cover_only_issues_of_the_project_repository():
    svc, _, graphql = service(items={84: VALUES, 86: {"status": "Backlog"}})
    graphql.repository = "octo/other"
    listing = svc.list_statuses(PROJECT)
    assert listing.available and listing.by_issue == {}
    assert listing.for_issue(84).state == "not_in_project"


def test_settings_access_test_reports_token_type_scopes_and_missing_fields():
    svc, _, graphql = service(scopes=["read:project", "repo"])
    report = svc.test_access(PROJECT)
    assert report.ok and report.access.kind_label == "Classic personal access token"
    assert report.access.info.scopes == ["read:project", "repo"] and report.access.warning
    assert "All configured fields were found" in report.message
    graphql.fields = ("Status",)
    report = svc.test_access(PROJECT.model_copy(update={"project_approval_type_field": "Kind"}))
    assert not report.ok and report.missing_fields == ["Kind", "Approval Decision"]
    assert "ghp_" not in report.model_dump_json()
