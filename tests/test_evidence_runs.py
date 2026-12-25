"""Evidence Check inside runs (Slice 6, Part E): stages, failures that keep the proposal, re-run action."""

from __future__ import annotations

import pytest

from app.db.runs import DuplicateRunError
from app.domain.errors import GitHubError, LLMError
from app.domain.states import KIND_EVIDENCE, RunState
from tests.conftest import make_item, run_queued, valid_analysis


def assessment(*items) -> dict:
    return {"assessments": [{"id": cid, "relation": relation, "reason": "Same area.", "quote_from_target": "",
                             "quote_from_candidate": quote} for cid, relation, quote in items],
            "note": "One candidate.", "uncertainty": "medium"}


@pytest.fixture
def with_candidate(fake_github):
    fake_github.items = {20: make_item(20, "Swap lateral obstacles", "Replace lateral obstacles with jump obstacles.",
                                       kind="pr", merged=True)}
    return fake_github


def svc(app):
    return app.extensions["factory"]


def project(app):
    return svc(app).projects.get("demo")


def analyze_now(app, number=84):
    services = svc(app)
    run = services.scheduler.request_analysis(project(app), number)
    run_queued(app)
    return services.runs.get(run.id)


def test_an_analysis_run_stores_the_proposal_and_a_linked_evidence_check(app, with_candidate, fake_llm):
    fake_llm.responses = [valid_analysis(), assessment(("C1", "possibly_resolved_by", "Replace lateral obstacles"))]
    run = analyze_now(app)
    services = svc(app)
    assert run.state == RunState.SUCCEEDED and run.proposal_id
    check = services.evidence_store.latest("demo", 84)
    assert (check.proposal_id, check.run_id, check.status) == (run.proposal_id, run.id, "complete")
    assert [(c.number, c.relation) for c in check.candidates] == [(20, "possibly_resolved_by")]
    assert services.evidence_store.by_runs([run.id])[run.id].status == "complete"
    with services.db.engine.connect() as connection:
        snapshot_ids = connection.exec_driver_sql(
            "SELECT p.snapshot_id, e.issue_snapshot_id FROM proposals p JOIN evidence_checks e "
            "ON e.proposal_id = p.id").fetchall()
    assert snapshot_ids and all(a == b for a, b in snapshot_ids)  # the check reuses the proposal's issue snapshot


def test_an_ollama_failure_in_the_evidence_check_keeps_the_proposal(app, with_candidate, fake_llm):
    fake_llm.responses = [valid_analysis(), LLMError("Could not connect to Ollama.", code="LLM_UNAVAILABLE")]
    run = analyze_now(app)
    services = svc(app)
    assert run.state == RunState.SUCCEEDED
    assert services.proposals.latest("demo", 84).proposal_id == run.proposal_id
    check = services.evidence_store.latest("demo", 84)
    assert check.status == "partial" and check.error_code == "LLM_UNAVAILABLE"
    assert [c.number for c in check.candidates] == [20]


def test_a_crashing_evidence_check_is_stored_as_failed_and_the_run_still_succeeds(app, fake_llm, monkeypatch):
    def crash(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(svc(app).evidence, "run", crash)
    run = analyze_now(app)
    check = svc(app).evidence_store.latest("demo", 84)
    assert run.state == RunState.SUCCEEDED and run.proposal_id
    assert (check.status, check.error_code, check.proposal_id) == ("failed", "INTERNAL_ERROR", run.proposal_id)


def test_rerun_evidence_check_adds_a_record_and_keeps_the_proposal(app, with_candidate, fake_llm):
    fake_llm.responses = [valid_analysis(), assessment(("C1", "related", ""))]
    analysis = analyze_now(app)
    services = svc(app)
    fake_llm.responses = [assessment(("C1", "not_related", ""))]
    rerun = services.scheduler.request_evidence_check(project(app), 84)
    assert rerun.kind == KIND_EVIDENCE and rerun.prompt_version == "evidence-assessment/v1"
    run_queued(app)
    rerun = services.runs.get(rerun.id)
    assert rerun.state == RunState.SUCCEEDED and rerun.proposal_id is None
    history = services.evidence_store.history("demo", 84)
    assert len(history) == 2 and history[0].run_id == rerun.id
    latest = services.evidence_store.latest("demo", 84)
    assert latest.proposal_id == analysis.proposal_id and latest.candidates[0].relation == "not_related"
    assert services.proposals.latest("demo", 84).proposal_id == analysis.proposal_id
    assert len(services.proposals.history("demo", 84)) == 1


def test_duplicate_clicks_cannot_queue_parallel_evidence_checks(app):
    services = svc(app)
    services.scheduler.request_evidence_check(project(app), 84)
    with pytest.raises(DuplicateRunError, match="already has an Evidence Check in progress"):
        services.scheduler.request_evidence_check(project(app), 84)


def test_no_evidence_rerun_while_an_analysis_is_active(app):
    services = svc(app)
    services.scheduler.request_analysis(project(app), 86)
    with pytest.raises(DuplicateRunError, match="it includes an Evidence Check"):
        services.scheduler.request_evidence_check(project(app), 86)


def test_evidence_rerun_fails_when_github_cannot_be_searched(app, fake_github):
    services = svc(app)
    run = services.scheduler.request_evidence_check(project(app), 84)
    fake_github.search_error = fake_github.timeline_error = GitHubError("GitHub is down.")
    fake_github.error = None
    original_list = fake_github.list_open_issues

    def failing_list(*args, **kwargs):
        raise GitHubError("GitHub is down.")

    fake_github.list_open_issues = failing_list
    run_queued(app)
    fake_github.list_open_issues = original_list
    run = services.runs.get(run.id)
    assert run.state == RunState.FAILED and run.error_code == "GITHUB_UNAVAILABLE"
    assert services.evidence_store.latest("demo", 84).status == "failed"


def test_batch_analysis_runs_the_evidence_check_for_each_issue(app, fake_github, fake_llm):
    services = svc(app)
    open_issues = {issue.number: issue for issue in fake_github.issues if issue.repository == "octo/demo"}
    result = services.scheduler.request_batch(project(app), [84, 86], open_issues)
    run_queued(app)
    assert len(result.queued) == 2
    checks = services.evidence_store.latest_by_issue("demo")
    assert set(checks) == {84, 86} and all(check.status == "complete" for check in checks.values())
    assert len(fake_llm.calls) == 2  # one analysis each; no candidates, so the assessment step was skipped
