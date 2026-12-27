"""Slice 4: background worker, queue limits, batch analysis, duplicate prevention and the polling API."""

from __future__ import annotations

import re
import threading
import time

import pytest

from app import create_app
from app.domain.errors import GitHubError, LLMError
from app.domain.states import RunState
from app.schemas.project import ProjectConfig
from app.services.worker import AnalysisWorker, QueueFullError
from tests.conftest import FakeLLMProvider, analyze, set_csrf, valid_analysis

PROJECT = ProjectConfig(slug="demo", name="Demo", repository="octo/demo", dev_branch="dev", stable_branch="main",
                        stack="flutter")


def services_of(app):
    return app.extensions["factory"]


def text(response) -> str:
    return response.get_data(as_text=True)


def wait_for(condition, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError("Condition not reached before the timeout.")


def batch(client, *numbers, **fields):
    token = set_csrf(client)
    return client.post("/issues/analyze-batch",
                       data={"csrf_token": token, "numbers": [str(number) for number in numbers], **fields})


class BlockingLLM(FakeLLMProvider):
    """Holds every model call until the test releases it, and records how many calls overlapped."""

    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()
        self.entered = threading.Event()
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    def complete_json(self, messages, schema):
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        self.entered.set()
        try:
            if not self.release.wait(10):
                raise AssertionError("The test never released the model call.")
            return super().complete_json(messages, schema)
        finally:
            with self._lock:
                self.active -= 1


# ---------------------------------------------------------------- worker


def test_worker_processes_runs_in_order_and_survives_a_crashing_run():
    seen: list[int] = []
    finished = threading.Event()

    def handler(run_id, project):
        seen.append(run_id)
        if run_id == 1:
            raise RuntimeError("boom")
        if run_id == 3:
            finished.set()

    worker = AnalysisWorker(handler, capacity=5)
    try:
        for run_id in (1, 2, 3):
            worker.submit(run_id, PROJECT)
        assert worker.is_running
        assert finished.wait(5)
    finally:
        worker.stop()
    assert seen == [1, 2, 3]
    assert not worker.is_running


def test_worker_refuses_runs_beyond_its_capacity():
    worker = AnalysisWorker(lambda run_id, project: None, capacity=2, autostart=False)
    worker.submit(1, PROJECT)
    worker.submit(2, PROJECT)
    assert (worker.pending, worker.free_slots) == (2, 0)
    with pytest.raises(QueueFullError) as error:
        worker.submit(3, PROJECT)
    assert error.value.code == "QUEUE_FULL"
    assert not worker.is_running
    assert worker.run_pending() == 2
    assert worker.free_slots == 2


# ---------------------------------------------------------------- real background thread


@pytest.fixture
def threaded(settings, fake_github):
    llm = BlockingLLM()
    application = create_app(settings.with_overrides(start_worker=True), github_reader=fake_github, llm_provider=llm)
    yield application, llm
    llm.release.set()
    services_of(application).close()


def test_background_thread_analyzes_one_issue_at_a_time(threaded):
    application, llm = threaded
    svc = services_of(application)
    client = application.test_client()
    assert svc.worker.is_running

    assert analyze(client, 84, wait=False).status_code == 302
    assert analyze(client, 86, wait=False).status_code == 302
    assert llm.entered.wait(5)
    wait_for(lambda: svc.runs.get(1).state == RunState.RUNNING)
    assert svc.runs.get(2).state == RunState.QUEUED

    runs = {run["id"]: run for run in client.get("/api/runs?ids=1,2").get_json()["runs"]}
    assert runs[1]["status_text"] == "Running: waiting for fake-model:1b"
    assert runs[2]["status_text"] == "Waiting in the queue (position 1)"
    assert "Waiting in the queue (position 1)" in text(client.get("/issues/86"))
    assert "Analyzing (execution #1) · 1 waiting" in text(client.get("/"))

    llm.release.set()
    wait_for(lambda: not svc.runs.get(1).is_active and not svc.runs.get(2).is_active)
    assert [svc.runs.get(run_id).state for run_id in (1, 2)] == [RunState.SUCCEEDED, RunState.SUCCEEDED]
    assert llm.max_active == 1
    assert svc.proposals.latest("demo", 84) is not None
    assert "Analysis completed in" in text(client.get("/issues/84?run=1"))


def test_closing_the_app_stops_the_worker_thread(settings, fake_github, fake_llm):
    application = create_app(settings.with_overrides(start_worker=True), github_reader=fake_github,
                             llm_provider=fake_llm)
    worker = services_of(application).worker
    assert worker.is_running
    services_of(application).close()
    assert not worker.is_running


# ---------------------------------------------------------------- single analysis


def test_queued_analysis_shows_live_progress_instead_of_the_form(client, fake_llm):
    response = analyze(client, 84, wait=False)
    assert response.headers["Location"].endswith("/issues/84?run=1#analysis")
    html = text(client.get("/issues/84?run=1"))
    assert "Analysis of issue #84 queued as execution #1. It is next in the queue" in html
    assert 'data-run-id="1"' in html and "data-run-active" in html
    assert 'data-run-done-url="/issues/84?run=1#analysis"' in html
    assert "Waiting in the queue (position 1)" in html
    assert 'action="/issues/84/analyze"' not in html
    assert "Analysis completed in" not in html
    assert "<script>" not in html and not re.search(r"\sstyle=", html)
    assert fake_llm.calls == []


def test_second_click_while_queued_does_not_create_another_run(client, fake_llm):
    analyze(client, 84, wait=False)
    response = analyze(client, 84, wait=False)
    assert response.headers["Location"].endswith("/issues/84#analysis")
    assert "Issue #84 already has an analysis in progress (execution #1)." in text(client.get("/issues/84"))
    assert services_of(client.application).runs.count() == 1
    assert services_of(client.application).worker.run_pending() == 1
    assert len(fake_llm.calls) == 1


def test_completion_notice_is_shown_only_for_the_finished_run(client):
    analyze(client, 84)
    assert "Analysis completed in" in text(client.get("/issues/84?run=1"))
    assert "Analysis completed in" not in text(client.get("/issues/84"))
    assert "Analysis completed in" not in text(client.get("/issues/84?run=7"))


def test_full_queue_refuses_analyses_without_recording_runs(settings, fake_github, fake_llm):
    application = create_app(settings.with_overrides(queue_capacity=1), github_reader=fake_github,
                             llm_provider=fake_llm)
    try:
        client = application.test_client()
        analyze(client, 84, wait=False)
        response = analyze(client, 86, wait=False)
        assert response.headers["Location"].endswith("/issues/86")
        html = text(client.get("/issues/86"))
        assert "The analysis queue has room for 0 more runs, but 1 was requested." in html
        assert "Wait for the queued analyses to finish" in html
        assert services_of(application).runs.count() == 1
    finally:
        services_of(application).close()


def test_run_rejected_by_the_worker_is_closed_as_failed(client, monkeypatch):
    svc = services_of(client.application)

    def refuse(run_id, project):
        raise QueueFullError("The analysis queue already holds 50 runs.")

    monkeypatch.setattr(svc.worker, "submit", refuse)
    analyze(client, 84, wait=False)
    run = svc.runs.get(1)
    assert run.state == RunState.FAILED and run.error_code == "QUEUE_FULL"
    html = text(client.get("/issues/84"))
    assert "The analysis queue already holds 50 runs." in html
    assert "The latest analysis failed" in html


def test_runs_left_in_the_memory_queue_are_interrupted_by_a_restart(settings, fake_github):
    first = create_app(settings, github_reader=fake_github, llm_provider=FakeLLMProvider())
    analyze(first.test_client(), 84, wait=False)
    services_of(first).close()
    second = create_app(settings, github_reader=fake_github, llm_provider=FakeLLMProvider())
    try:
        run = services_of(second).runs.get(1)
        assert run.state == RunState.INTERRUPTED and run.error_code == "INTERRUPTED_BY_RESTART"
        html = text(second.test_client().get("/issues/84"))
        assert 'action="/issues/84/analyze"' in html
        assert "INTERRUPTED_BY_RESTART" in html
    finally:
        services_of(second).close()


# ---------------------------------------------------------------- batch analysis


def test_batch_queues_selected_issues_under_one_batch_id(client, fake_llm):
    svc = services_of(client.application)
    analyze(client, 84)
    response = batch(client, 86, 87, 86)
    location = response.headers["Location"]
    match = re.search(r"/executions/\?batch=([0-9a-f]{8})$", location)
    assert match, location
    batch_id = match.group(1)

    runs = svc.runs.list(batch_id=batch_id)
    assert sorted(run.issue_number for run in runs) == [86, 87]
    assert {run.trigger for run in runs} == {"batch"}
    assert {run.state for run in runs} == {RunState.QUEUED}
    assert {run.issue_title for run in runs} == {"Crash when pausing the game", "Add a leaderboard"}

    html = text(client.get(location))
    assert f"Batch {batch_id}: 2 analyses queued (#86, #87). They run one at a time" in html
    assert f"Showing the executions of batch <code>{batch_id}</code>" in html
    assert 'href="/executions/2"' in html and 'href="/executions/3"' in html
    assert 'href="/executions/1"' not in html

    assert svc.worker.run_pending() == 2
    assert {svc.runs.get(run.id).state for run in runs} == {RunState.SUCCEEDED}
    assert len(fake_llm.calls) == 3


def test_batch_larger_than_the_project_limit_is_refused(client):
    response = batch(client, 84, 86, 87, 1, 2, 3)
    assert response.headers["Location"].endswith("/issues/")
    html = text(client.get("/issues/"))
    assert "You selected 6 issues, but Demo Project allows at most 5 per batch." in html
    assert services_of(client.application).runs.count() == 0


@pytest.mark.parametrize(("numbers", "message"), [
    ((), "Select at least one issue to analyze."),
    (("abc",), "The selection contains an invalid issue number."),
])
def test_batch_rejects_an_empty_or_invalid_selection(client, numbers, message):
    batch(client, *numbers)
    assert message in text(client.get("/issues/"))
    assert services_of(client.application).runs.count() == 0


def test_batch_skips_issues_in_progress_or_not_open(client):
    analyze(client, 84, wait=False)
    response = batch(client, 84, 86, 999)
    html = text(client.get(response.headers["Location"]))
    assert "Issue #84 was skipped: an analysis is already queued or running." in html
    assert "Issue #999 was skipped: it is not an open issue in this repository." in html
    assert ": 1 analysis queued (#86)." in html
    assert services_of(client.application).runs.count() == 2


def test_batch_with_nothing_to_queue_returns_to_the_filtered_list(client):
    analyze(client, 84, wait=False)
    response = batch(client, 84, analysis="pending")
    assert response.headers["Location"].endswith("/issues/?analysis=pending")
    html = text(client.get("/issues/"))
    assert "No analyses were queued." in html
    assert services_of(client.application).runs.count() == 1


def test_batch_requires_csrf_token(client):
    response = client.post("/issues/analyze-batch", data={"numbers": ["84"]})
    assert response.status_code == 400
    assert services_of(client.application).runs.count() == 0


def test_batch_reports_github_errors_without_queueing(client, fake_github):
    fake_github.error = GitHubError("GitHub is unreachable right now.")
    batch(client, 84)
    assert "GitHub is unreachable right now." in text(client.get("/issues/"))
    assert services_of(client.application).runs.count() == 0


def test_batch_keeps_going_after_a_failed_analysis(client, fake_llm):
    fake_llm.responses = [LLMError("Could not connect to Ollama at http://127.0.0.1:11434."), valid_analysis()]
    batch(client, 84, 86)
    svc = services_of(client.application)
    assert svc.worker.run_pending() == 2
    first, second = svc.runs.get(1), svc.runs.get(2)
    assert (first.state, first.error_code) == (RunState.FAILED, "LLM_UNAVAILABLE")
    assert second.state == RunState.SUCCEEDED


# ---------------------------------------------------------------- polling API


def test_runs_api_reports_queue_positions_and_results(client):
    analyze(client, 84, wait=False)
    analyze(client, 86, wait=False)
    response = client.get("/api/runs?ids=2,1,1,99")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    first, second = response.get_json()["runs"]
    assert first == {
        "id": 1, "project": "demo", "kind": "issue_analysis", "issue_number": 84, "state": "queued",
        "state_label": "Queued", "is_active": True, "queue_position": 1,
        "status_text": "Waiting in the queue (position 1)",
        "progress": None, "duration_ms": None, "proposal_id": None, "error_code": None, "error_message": None,
        "detail_url": "/executions/1",
    }
    assert (second["id"], second["queue_position"]) == (2, 2)

    services_of(client.application).worker.run_pending()
    done = client.get("/api/runs/1").get_json()
    assert done["state"] == "succeeded" and done["is_active"] is False
    assert done["status_text"] == "Succeeded" and done["queue_position"] is None
    assert done["proposal_id"] and isinstance(done["duration_ms"], int)


@pytest.mark.parametrize("query", ["", "?ids=", "?ids=abc", "?ids=0", "?ids=" + ",".join(map(str, range(1, 52)))])
def test_runs_api_rejects_invalid_id_lists(client, query):
    response = client.get(f"/api/runs{query}")
    assert response.status_code == 400
    assert response.get_json()["message"] == "Provide 1 to 50 execution numbers, for example ?ids=1,2."


def test_runs_api_returns_json_for_unknown_runs(client):
    response = client.get("/api/runs/99")
    assert response.status_code == 404
    assert response.get_json()["message"] == "Execution #99 does not exist."


# ---------------------------------------------------------------- dashboard, issue list, executions


def stat(html: str, label: str) -> int:
    match = re.search(r'<span class="stat-value">(\d+)</span><span class="stat-label">' + re.escape(label), html)
    assert match, label
    return int(match.group(1))


def test_dashboard_counts_issues_waiting_for_analysis_and_runs_in_progress(client):
    html = text(client.get("/"))
    assert 'href="/issues/?analysis=pending&amp;select=pending"' in html
    assert "Background worker</strong> — Stopped" in html
    assert stat(html, "Need analysis (new or changed)") == 3
    assert stat(html, "Executions in progress") == 0

    analyze(client, 84)
    analyze(client, 86, wait=False)
    html = text(client.get("/"))
    assert stat(html, "Need analysis (new or changed)") == 1
    assert stat(html, "Executions in progress") == 1
    assert 'href="/executions/2"' in html


def test_issue_list_preselects_new_or_changed_issues_up_to_the_batch_limit(client):
    analyze(client, 84)
    html = text(client.get("/issues/?analysis=pending&select=pending"))
    assert re.search(r'value="86"[^>]*checked', html) and re.search(r'value="87"[^>]*checked', html)
    assert 'value="84"' not in html
    assert "2 of 5 selected" in html

    analyzed = text(client.get("/issues/?analysis=analyzed"))
    assert 'value="84"' in analyzed and 'value="86"' not in analyzed


def test_issue_list_marks_issues_with_an_analysis_in_progress(client):
    analyze(client, 86, wait=False)
    html = text(client.get("/issues/?analysis=active"))
    assert re.search(r'value="86"[^>]*disabled', html)
    assert 'value="84"' not in html
    assert 'data-run-text="1">Waiting in the queue (position 1)' in html


def test_unknown_analysis_filter_shows_every_issue(client):
    html = text(client.get("/issues/?analysis=bogus"))
    assert all(f'value="{number}"' in html for number in (84, 86, 87))


def test_settings_page_describes_the_background_worker(client):
    html = text(client.get("/settings/"))
    assert "Background worker" in html
