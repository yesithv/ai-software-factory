"""Web interface tests (English UI, read-only GitHub data, error states and request protections)."""

from __future__ import annotations

import re

import pytest

from app.domain.errors import GitHubError
from tests.conftest import set_csrf

PAGES = ["/", "/projects/", "/issues/", "/issues/84", "/executions/", "/settings/"]


@pytest.mark.parametrize("path", PAGES)
def test_pages_render_in_english(client, path):
    response = client.get(path)
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '<html lang="en-US">' in html
    assert "AI Software Factory" in html


@pytest.mark.parametrize("path", PAGES)
def test_pages_send_security_headers(client, path):
    response = client.get(path)
    assert "script-src 'self'" in response.headers["Content-Security-Policy"]
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_templates_use_no_inline_scripts_or_styles(client):
    for path in PAGES:
        html = client.get(path).get_data(as_text=True)
        assert "<script>" not in html
        assert not re.search(r"\sstyle=", html)
        assert not re.search(r"\son[a-z]+=", html)


def test_issue_list_shows_real_reader_data_for_active_project(client, fake_github):
    html = client.get("/issues/").get_data(as_text=True)
    assert "#84" in html and "Replace lateral obstacles" in html
    assert "#86" in html and "#87" in html
    assert "Second project issue" not in html
    assert "Showing 3 of 3 open issues" in html
    assert ("list", "octo/demo", False) in fake_github.calls


def test_issue_list_filters_by_text_number_and_label(client):
    html = client.get("/issues/?q=leaderboard").get_data(as_text=True)
    assert "Add a leaderboard" in html and "Crash when pausing" not in html
    html = client.get("/issues/?q=%2386").get_data(as_text=True)
    assert "Crash when pausing" in html and "Add a leaderboard" not in html
    html = client.get("/issues/?label=bug").get_data(as_text=True)
    assert "Crash when pausing" in html and "Replace lateral" not in html
    html = client.get("/issues/?q=zzz-no-match").get_data(as_text=True)
    assert "No matching issues" in html


def test_refresh_forces_a_new_github_read(client, fake_github):
    client.get("/issues/?refresh=1")
    assert ("list", "octo/demo", True) in fake_github.calls


def test_github_error_shows_guidance_and_no_placeholder_issues(client, fake_github):
    fake_github.error = GitHubError("GitHub rate limit exceeded.", code="GITHUB_RATE_LIMITED", detail="HTTP 403")
    for path in ("/issues/", "/"):
        html = client.get(path).get_data(as_text=True)
        assert "GitHub rate limit exceeded." in html
        assert "How to fix it:" in html
        assert "GITHUB_TOKEN" in html
        assert "GITHUB_RATE_LIMITED" in html
        assert "Replace lateral obstacles" not in html


def test_issue_detail_separates_confirmed_source_from_ai_area(client):
    html = client.get("/issues/84").get_data(as_text=True)
    assert "Replace lateral obstacles with jump obstacles" in html
    assert "Do not add more obstacles." in html
    assert "Confirmed source: GitHub" in html
    assert "AI analysis" in html
    assert "Open in GitHub" in html


def test_issue_detail_escapes_issue_content(client, fake_github):
    from tests.conftest import make_issue

    fake_github.issues.append(make_issue(99, "<script>alert(1)</script>", "<img src=x onerror=alert(1)>"))
    html = client.get("/issues/99").get_data(as_text=True)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<img src=x" not in html


def test_unknown_issue_returns_404_with_guidance(client):
    response = client.get("/issues/12345")
    assert response.status_code == 404
    html = response.get_data(as_text=True)
    assert "GITHUB_NOT_FOUND" in html
    assert "How to fix it:" in html


def test_github_outage_on_issue_detail_returns_502(client, fake_github):
    fake_github.error = GitHubError("Could not connect to GitHub (ConnectError).", code="GITHUB_UNAVAILABLE")
    assert client.get("/issues/84").status_code == 502


def test_switching_project_changes_the_repository(client, fake_github):
    token = set_csrf(client)
    response = client.post("/projects/activate", data={"slug": "second", "csrf_token": token, "next": "/issues/"})
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/issues/")
    html = client.get("/issues/").get_data(as_text=True)
    assert "Second project issue" in html
    assert "Replace lateral obstacles" not in html
    assert ("list", "octo/second", False) in fake_github.calls


def test_activate_rejects_unknown_project_and_external_redirects(client):
    token = set_csrf(client)
    response = client.post("/projects/activate", data={"slug": "nope", "csrf_token": token})
    assert response.status_code == 404
    response = client.post("/projects/activate", data={"slug": "demo", "csrf_token": token, "next": "https://evil.example"})
    assert response.status_code == 302
    assert "evil.example" not in response.headers["Location"]


def test_post_without_csrf_token_is_rejected(client):
    response = client.post("/projects/activate", data={"slug": "second"})
    assert response.status_code == 400
    assert "session expired" in response.get_data(as_text=True)


@pytest.mark.parametrize("host", ["evil.example.com", "192.168.1.20:5000", "attacker.localhost.example"])
def test_rejects_non_local_host_headers(client, host):
    response = client.get("/", headers={"Host": host})
    assert response.status_code == 400
    assert "Invalid Host header" in response.get_data(as_text=True)


@pytest.mark.parametrize("host", ["127.0.0.1:5000", "localhost:5000", "[::1]:5000"])
def test_accepts_local_host_headers(client, host):
    assert client.get("/", headers={"Host": host}).status_code == 200


def test_settings_page_tests_github_connection(client, fake_github):
    token = set_csrf(client)
    response = client.post("/settings/test-github", data={"csrf_token": token}, follow_redirects=True)
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Connected to GitHub (fake)" in html
    assert ("status", "octo/demo") in fake_github.calls


def test_settings_page_never_shows_token(tmp_path, projects_file, fake_github):
    from app import create_app
    from app.config import Settings

    secret = "ghp_" + "z" * 36
    app = create_app(
        Settings(instance_path=tmp_path / "inst", projects_file=projects_file, secret_key="k", github_token=secret,
                 start_worker=False, testing=True),
        github_reader=fake_github,
    )
    html = app.test_client().get("/settings/").get_data(as_text=True)
    assert secret not in html
    assert "Token configured" in html


def test_anonymous_mode_shows_rate_limit_warning(client):
    html = client.get("/").get_data(as_text=True)
    assert "anonymous" in html.lower()
    assert "60 requests per hour" in html


def test_unknown_route_uses_english_error_page(client):
    response = client.get("/does-not-exist")
    assert response.status_code == 404
    assert "Page not found" in response.get_data(as_text=True)


def test_no_projects_shows_empty_state(tmp_path, fake_github, fake_llm):
    from app import create_app
    from app.config import Settings

    app = create_app(
        Settings(instance_path=tmp_path / "inst", projects_file=tmp_path / "none.json", secret_key="k",
                 start_worker=False, testing=True),
        github_reader=fake_github,
        llm_provider=fake_llm,
    )
    client = app.test_client()
    for path in ("/", "/issues/"):
        response = client.get(path)
        assert response.status_code == 200
        assert "No projects configured" in response.get_data(as_text=True)
