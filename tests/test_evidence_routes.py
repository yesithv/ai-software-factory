"""Evidence Check and GitHub Project status in the UI (Slice 6, Part D)."""

from __future__ import annotations

import json
import re

import pytest

from app import create_app
from app.domain.errors import GitHubError, LLMError
from app.schemas.evidence import TimelineLinks
from app.schemas.project_status import TokenInfo
from tests.conftest import (
    TEST_PROJECTS,
    FakeGitHubReader,
    FakeLLMProvider,
    FakeProjectReader,
    analyze,
    make_item,
    run_queued,
    set_csrf,
    valid_analysis,
)
from tests.test_ui_language import assert_english, visible_text

BOARD_URL = "https://github.com/users/octo/projects/2"
PROJECT_VALUES = {84: {"status": "Needs Approval", "approval_type": "Development", "approval_decision": "Pending"}}


def assessment() -> dict:
    # Candidates (ranked): C1 #40 linked by the timeline, C2 #30, C3 #20, C4 #50.
    return {"assessments": [
        {"id": "C1", "relation": "related", "reason": "Same obstacles, different change.", "quote_from_target": "",
         "quote_from_candidate": ""},
        {"id": "C2", "relation": "possible_duplicate", "reason": "Asks for the same replacement.",
         "quote_from_target": "Replace lateral obstacles", "quote_from_candidate": "Replace lateral obstacles"},
        {"id": "C3", "relation": "possibly_resolved_by", "reason": "The merged change swaps the obstacles.",
         "quote_from_target": "jump obstacles", "quote_from_candidate": "jump obstacles in every race"},
        {"id": "C4", "relation": "not_related", "reason": "About the camera.", "quote_from_target": "",
         "quote_from_candidate": ""},
    ], "note": "One possible duplicate and one possible fix.", "uncertainty": "medium"}


@pytest.fixture
def evidence_github(issues):
    reader = FakeGitHubReader(issues, auth_mode="token")
    reader.items = {
        20: make_item(20, "Swap lateral obstacles for jump obstacles",
                      "Replace lateral obstacles with jump obstacles in every race.", kind="pr", merged=True),
        30: make_item(30, "Replace lateral obstacles", "Replace lateral obstacles with jump obstacles.", state="open"),
        40: make_item(40, "Obstacle art refresh", "New sprites for every obstacle.", state_reason="completed"),
        50: make_item(50, "Lateral camera shake", "The lateral camera shakes.", state_reason="not_planned"),
    }
    reader.timelines = {84: TimelineLinks(cross_references=[reader.items[40]])}
    return reader


@pytest.fixture
def board_app(settings, tmp_path, evidence_github):
    projects = json.loads(json.dumps(TEST_PROJECTS))
    projects["projects"][0]["github_project_url"] = BOARD_URL
    projects_file = tmp_path / "board-projects.json"
    projects_file.write_text(json.dumps(projects), encoding="utf-8")
    llm = FakeLLMProvider([valid_analysis(), assessment()])
    application = create_app(settings.with_overrides(projects_file=projects_file), github_reader=evidence_github,
                             llm_provider=llm, project_reader=FakeProjectReader(PROJECT_VALUES))
    application.config["fake_llm"] = llm
    yield application
    application.extensions["factory"].close()


@pytest.fixture
def board_client(board_app):
    return board_app.test_client()


def section(html: str, heading: str) -> str:
    start = html.index(f">{heading}<")
    return html[start:start + 6000]


# ---------------------------------------------------------------- issue page


def test_issue_page_shows_evidence_groups_in_order_with_candidate_badges(board_client):
    analyze(board_client, 84)
    html = board_client.get("/issues/84").get_data(as_text=True)
    text = visible_text(html[html.index('id="evidence"'):])
    order = [text.index(title) for title in ("Linked on GitHub", "Possible duplicates", "Possibly resolved by",
                                             "\nRelated\n", "Reviewed – not related (1)")]
    assert order == sorted(order)
    assert text.count("Candidate – not confirmed") == 4
    assert "#30 Replace lateral obstacles" in text and "#20 Swap lateral obstacles for jump obstacles" in text
    assert 'href="https://github.com/octo/demo/pull/20"' in html and 'href="https://github.com/octo/demo/issues/40"' in html
    linked = section(html, "Linked on GitHub")
    assert "#40 Obstacle art refresh" in linked and "AI: Related" in linked and "GitHub timeline" in linked
    for expected in ("Complete", "Sources searched", "GitHub issue search (open and closed)", "Issue timeline",
                     "4 assessed by the model of 4 retrieved", "Exact search queries (2)",
                     "repo:octo/demo is:pr is:merged", "Merged", "Closed as completed", "Found in this issue",
                     "Found in #30", "AI reason:", "One possible duplicate and one possible fix.",
                     "Re-run evidence check"):
        assert expected in text, expected


def test_project_status_block_shows_the_field_values(board_client):
    text = visible_text(board_client.get("/issues/84").get_data(as_text=True))
    assert "GitHub Project status" in text
    for value in ("Needs Approval", "Development", "Pending", "Read-only, refreshed every 5 minutes."):
        assert value in text
    assert "Not in project" in visible_text(board_client.get("/issues/86").get_data(as_text=True))


def test_coming_later_is_gone_for_built_features_and_kept_for_pull_requests(board_client):
    analyze(board_client, 84)
    assert "Coming later" not in board_client.get("/issues/84").get_data(as_text=True)
    dashboard = visible_text(board_client.get("/").get_data(as_text=True))
    assert "Coming later" in dashboard and "Pull request" in dashboard  # opening PRs comes in Slice 9
    settings_page = board_client.get("/settings/").get_data(as_text=True)
    assert "Coming later" not in settings_page and "Development readiness" in settings_page


def test_no_label_presents_a_candidate_as_confirmed(board_client):
    analyze(board_client, 84)
    html = board_client.get("/issues/84").get_data(as_text=True)
    lines = visible_text(html[html.index('id="evidence"'):]).splitlines()
    assert not [line for line in lines if re.match(r"(Confirmed|Duplicate of|Fixed by|Resolved by|Is a duplicate)\b",
                                                   line, re.IGNORECASE)]
    assert "Candidate – not confirmed" in lines


def test_empty_state_carries_the_disclaimer(client, fake_github):
    analyze(client, 86)
    text = visible_text(client.get("/issues/86").get_data(as_text=True))
    assert "No candidates found. This does not prove there are no duplicates." in text


def test_partial_and_failed_checks_explain_what_happened(client, fake_github, fake_llm):
    fake_github.items = {20: make_item(20, "Replace lateral obstacles", "Swap them.", kind="pr", merged=True)}
    fake_llm.responses = [valid_analysis(), LLMError("Could not connect to Ollama.", code="LLM_UNAVAILABLE")]
    analyze(client, 84)
    text = visible_text(client.get("/issues/84").get_data(as_text=True))
    assert "Partial" in text and "The model could not assess the candidates: Could not connect to Ollama." in text
    assert "Retrieved but not assessed (1)" in text and "Error code:" in text

    fake_github.search_error = fake_github.timeline_error = GitHubError("GitHub is down.")
    fake_github.list_open_issues = lambda *a, **k: (_ for _ in ()).throw(GitHubError("GitHub is down."))
    token = set_csrf(client)
    client.post("/issues/84/evidence", data={"csrf_token": token})
    run_queued(client.application)
    text = visible_text(client.get("/issues/84").get_data(as_text=True))
    assert "Failed" in text and "GitHub issue search (open and closed) failed: GitHub is down." in text
    assert "Replace lateral obstacles with jump obstacles without adding more obstacles." in text  # proposal kept


def test_rerun_button_queues_once_and_protects_against_double_clicks(client, app):
    token = set_csrf(client)
    first = client.post("/issues/84/evidence", data={"csrf_token": token}, follow_redirects=True)
    assert "Evidence Check of issue #84 queued as execution #1." in visible_text(first.get_data(as_text=True))
    second = client.post("/issues/84/evidence", data={"csrf_token": token}, follow_redirects=True)
    text = visible_text(second.get_data(as_text=True))
    assert "Issue #84 already has an Evidence Check in progress. Its progress is shown below." in text
    assert "Evidence check in progress" in text
    assert app.extensions["factory"].runs.count(project_slug="demo") == 1


def test_rerun_is_refused_while_an_analysis_is_running(client):
    analyze(client, 84, wait=False)
    token = set_csrf(client)
    html = client.post("/issues/84/evidence", data={"csrf_token": token}, follow_redirects=True).get_data(as_text=True)
    assert "it includes an Evidence Check" in visible_text(html)
    assert "It runs a new Evidence Check when it finishes." in visible_text(html)


def test_earlier_checks_stay_viewable(board_client, board_app):
    analyze(board_client, 84)
    board_app.config["fake_llm"].responses = [assessment()]
    token = set_csrf(board_client)
    board_client.post("/issues/84/evidence", data={"csrf_token": token})
    run_queued(board_app)
    history = board_app.extensions["factory"].evidence_store.history("demo", 84)
    assert len(history) == 2
    text = visible_text(board_client.get(f"/issues/84/evidence/{history[1].id}").get_data(as_text=True))
    assert "Earlier Evidence Check." in text and "Earlier Evidence Checks (1)" in text
    assert board_client.get("/issues/84/evidence/9999").status_code == 404
    assert board_client.get(f"/issues/86/evidence/{history[1].id}").status_code == 404


# ---------------------------------------------------------------- other pages


def test_issues_page_has_evidence_and_project_status_columns_and_filter(board_client):
    analyze(board_client, 84)
    text = visible_text(board_client.get("/issues/").get_data(as_text=True))
    assert "Project status" in text and "Evidence check" in text and "Has candidates" in text
    assert "1 linked on GitHub" in text and "1 possible duplicate" in text and "1 possibly resolved" in text
    assert "Needs Approval" in text and "Not in project" in text and "Not checked" in text
    filtered = board_client.get("/issues/?evidence=candidates").get_data(as_text=True)
    assert re.findall(r'href="/issues/(\d+)"', filtered) == ["84"]
    assert re.findall(r'href="/issues/(\d+)"', board_client.get("/issues/?evidence=resolved").get_data(as_text=True)) == ["84"]


def test_issues_page_explains_unavailable_project_status_once(client):
    text = visible_text(client.get("/issues/").get_data(as_text=True))
    assert text.count("No GitHub Project is configured for this project.") == 1


def test_dashboard_counts_possible_duplicates_and_resolved_work(board_client):
    analyze(board_client, 84)
    html = board_client.get("/").get_data(as_text=True)
    for label in ("Issues with possible duplicates (candidates)", "Issues with possibly resolved work (candidates)"):
        assert re.search(r'<span class="stat-value">1</span><span class="stat-label">' + re.escape(label), html)
    assert 'href="/issues/?evidence=duplicates"' in html and "Evidence check" in visible_text(html)


def test_executions_show_the_evidence_check_next_to_the_run(board_client, board_app):
    analyze(board_client, 84)
    run = board_app.extensions["factory"].runs.latest_for_issue("demo", 84)
    list_text = visible_text(board_client.get("/executions/").get_data(as_text=True))
    assert "Issue analysis" in list_text and "Evidence check" in list_text and "Complete" in list_text
    detail = visible_text(board_client.get(f"/executions/{run.id}").get_data(as_text=True))
    assert "Kind" in detail and "View Evidence Check" in detail
    assert "a failed Evidence Check never removes the proposal" in detail


def test_settings_saves_the_github_project_and_tests_access_without_showing_the_token(client, app, fake_github):
    fake_github.token = TokenInfo(configured=True, kind="classic", scopes=["read:project", "repo"], login="octo")
    app.extensions["factory"].project_status._graphql = FakeProjectReader(PROJECT_VALUES)
    token = set_csrf(client)
    bad = client.post("/settings/github-project", data={"csrf_token": token, "github_project_url": "https://github.com/octo/demo",
                                                        "project_status_field": "Status",
                                                        "project_approval_type_field": "Approval Type",
                                                        "project_approval_decision_field": "Approval Decision"})
    assert bad.status_code == 400 and "Use a GitHub Project URL such as" in visible_text(bad.get_data(as_text=True))
    saved = client.post("/settings/github-project", data={
        "csrf_token": token, "github_project_url": BOARD_URL, "project_status_field": "Status",
        "project_approval_type_field": "Approval Type", "project_approval_decision_field": "Approval Decision",
    }, follow_redirects=True)
    text = visible_text(saved.get_data(as_text=True))
    assert "GitHub Project settings saved." in text and "User" in text and "octo" in text
    assert app.extensions["factory"].projects.get("demo").github_project_url == BOARD_URL
    tested = client.post("/settings/test-github-project", data={"csrf_token": token}, follow_redirects=True)
    text = visible_text(tested.get_data(as_text=True))
    assert "Token: Classic personal access token (scopes: read:project, repo)." in text
    assert "write-capable scopes (repo)" in text and "All configured fields were found." in text
    assert "ghp_" not in tested.get_data(as_text=True)


def test_new_pages_and_states_are_in_english(board_client, board_app, client):
    analyze(board_client, 84)
    check = board_app.extensions["factory"].evidence_store.latest("demo", 84)
    token = set_csrf(board_client)
    for path in ("/issues/84", f"/issues/84/evidence/{check.id}", "/issues/86", "/issues/?evidence=candidates",
                 "/issues/?evidence=duplicates", "/", "/settings/", "/executions/", f"/executions/{check.run_id}"):
        assert_english(board_client, path)
    assert_english(board_client, "/settings/test-github-project", method="post", data={"csrf_token": token})
    assert_english(board_client, "/issues/86/evidence", method="post", data={"csrf_token": token})
    assert_english(client, "/issues/")


def test_possible_duplicate_is_shown_next_to_the_recommendation(settings, tmp_path):
    # Prompt v1.1 leaves duplicates to the Evidence Check (#204 -> #203 in the regression suite); the issue page
    # must show the Evidence Check's possible duplicate right next to the analysis recommendation.
    from tests.conftest import make_issue

    github = FakeGitHubReader([make_issue(204, "Add a dark theme to Settings",
                                          "Please add a dark theme toggle in Settings. The rest of the app can stay "
                                          "light for now.")], auth_mode="token")
    github.items = {203: make_item(203, "Dark mode for the settings page",
                                   "Add a dark mode option to the Settings page.", state="open")}
    llm = FakeLLMProvider([
        valid_analysis(recommendation="ready_for_human_review", observed_facts=[], constraints=[]),
        {"assessments": [{"id": "C1", "relation": "possible_duplicate", "reason": "Same dark theme request.",
                          "quote_from_target": "dark theme", "quote_from_candidate": "Dark mode for the settings page"}],
         "note": "One possible duplicate.", "uncertainty": "low"},
    ])
    application = create_app(settings, github_reader=github, llm_provider=llm)
    try:
        client = application.test_client()
        analyze(client, 204)
        html = client.get("/issues/204").get_data(as_text=True)
        overview = html[html.index('class="meta-list meta-compact analysis-overview"'):]
        overview = overview[:overview.index("</dl>")]
        text = visible_text(overview)
        assert "Ready for human review" in text and "Evidence check: 1 possible duplicate" in text
        assert 'href="#evidence"' in overview
        assert "#203 Dark mode for the settings page" in visible_text(html[html.index('id="evidence"'):])
    finally:
        application.extensions["factory"].close()
