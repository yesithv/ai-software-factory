"""SQLite persistence: schema, run lifecycle, proposal history and the execution service."""

from __future__ import annotations

from datetime import timezone

import pytest
from sqlalchemy import func, select

from app.config import ConfigError
from app.db.database import SCHEMA_VERSION, Database
from app.db.models import IssueSnapshotRow, ProposalRow
from app.db.projects import SqlProjectRepository
from app.db.proposals import SqlProposalStore
from app.db.runs import DuplicateRunError, RunRepository
from app.domain.errors import LLMError
from app.domain.states import InvalidTransition, RunState
from app.schemas.project import ProjectConfig
from app.services.analysis_service import AnalysisService
from app.services.execution_service import ExecutionService
from tests.conftest import TEST_PROJECTS, FakeLLMProvider, valid_analysis

DEMO = ProjectConfig(**TEST_PROJECTS["projects"][0])
SECOND = ProjectConfig(**TEST_PROJECTS["projects"][1])


@pytest.fixture
def db(tmp_path):
    database = Database(f"sqlite:///{(tmp_path / 'factory.db').as_posix()}")
    database.init_schema()
    SqlProjectRepository(database).seed([DEMO, SECOND])
    yield database
    database.dispose()


@pytest.fixture
def runs(db):
    return RunRepository(db)


@pytest.fixture
def store(db):
    return SqlProposalStore(db)


def new_run(runs, number=84, project="demo", **kwargs):
    return runs.create(project, number, provider="fake-llm", model="fake-model:1b", prompt_version="issue-analysis/v1",
                       **kwargs)


def make_outcome(fake_github, llm=None, number=84):
    return AnalysisService(fake_github, llm or FakeLLMProvider()).analyze(DEMO, number)


def stored_proposal_id(db, fake_github, number=84) -> str:
    return SqlProposalStore(db).save("demo", make_outcome(fake_github, number=number).proposal).proposal_id


# ---------------------------------------------------------------- schema


def test_schema_version_is_recorded_and_init_is_idempotent(db):
    db.init_schema()
    with db.engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA user_version").scalar() == SCHEMA_VERSION
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1


def test_a_database_newer_than_the_factory_is_refused(db):
    with db.engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA user_version = 99")
    with pytest.raises(ConfigError, match="newer than this Factory version supports"):
        db.init_schema()


def test_only_sqlite_urls_are_accepted():
    with pytest.raises(ConfigError, match="SQLite URL"):
        Database("postgresql://localhost/factory")


# ---------------------------------------------------------------- runs


def test_run_lifecycle_records_state_and_timing(db, runs, fake_github):
    run = new_run(runs, issue_title="Obstacles")
    assert run.state is RunState.QUEUED
    assert run.queued_at.tzinfo == timezone.utc
    assert run.is_active

    started = runs.start(run.id)
    assert started.state is RunState.RUNNING and started.started_at is not None
    runs.set_progress(run.id, "Asking the model")
    assert runs.get(run.id).progress == "Asking the model"

    proposal_id = stored_proposal_id(db, fake_github)
    done = runs.succeed(run.id, proposal_id=proposal_id, attempts=1, warnings_count=2)
    assert done.state is RunState.SUCCEEDED
    assert done.proposal_id == proposal_id
    assert done.finished_at >= done.started_at
    assert done.duration_ms is not None and done.duration_ms >= 0
    assert (done.attempts, done.warnings_count, done.progress) == (1, 2, None)
    assert done.state_label == "Succeeded" and not done.is_active
    assert done.issue_url == "https://github.com/octo/demo/issues/84"


def test_finished_runs_cannot_change_state(runs):
    run = new_run(runs)
    runs.start(run.id)
    runs.fail(run.id, code="LLM_TIMEOUT", message="The model took too long.")
    with pytest.raises(InvalidTransition):
        runs.start(run.id)
    with pytest.raises(InvalidTransition):
        runs.succeed(run.id, proposal_id="x", attempts=1, warnings_count=0)


def test_only_one_active_run_per_issue(runs):
    first = new_run(runs)
    with pytest.raises(DuplicateRunError) as info:
        new_run(runs)
    assert info.value.code == "DUPLICATE_RUN"
    assert "already has an analysis in progress" in info.value.message
    new_run(runs, number=86)  # other issues are not blocked
    new_run(runs, project="second")  # same number in another project is a different issue
    runs.start(first.id)
    runs.fail(first.id, code="LLM_UNAVAILABLE", message="Ollama is not running.")
    assert new_run(runs).state is RunState.QUEUED  # allowed again once the first run finished


def test_failure_keeps_error_details_and_truncated_raw_output(runs):
    run = new_run(runs)
    runs.start(run.id)
    failed = runs.fail(run.id, code="LLM_INVALID_OUTPUT", message="Invalid JSON.", detail="line 1",
                       raw_output="x" * 60_000, attempts=2)
    assert failed.state is RunState.FAILED
    assert failed.failure.code == "LLM_INVALID_OUTPUT"
    assert failed.failure.message == "Invalid JSON."
    assert failed.failure.detail == "line 1"
    assert failed.failure.info.guidance
    assert len(failed.raw_output) == 50_000
    assert failed.attempts == 2


def test_interrupt_active_marks_unfinished_runs(db, runs, fake_github):
    queued = new_run(runs, number=84)
    running = new_run(runs, number=86)
    runs.start(running.id)
    finished = new_run(runs, number=87)
    runs.start(finished.id)
    runs.succeed(finished.id, proposal_id=stored_proposal_id(db, fake_github, 87), attempts=1, warnings_count=0)

    assert runs.interrupt_active() == 2
    for run_id in (queued.id, running.id):
        run = runs.get(run_id)
        assert run.state is RunState.INTERRUPTED
        assert run.error_code == "INTERRUPTED_BY_RESTART"
        assert run.finished_at is not None
    assert runs.get(running.id).duration_ms is not None
    assert runs.get(finished.id).state is RunState.SUCCEEDED
    assert runs.interrupt_active() == 0


def test_run_listing_filters_and_orders_newest_first(runs):
    ids = [new_run(runs, number=n).id for n in (84, 86)]
    other = new_run(runs, number=5, project="second")
    runs.start(ids[0])
    runs.fail(ids[0], code="LLM_TIMEOUT", message="Timeout.")

    assert [run.id for run in runs.list()] == [other.id, ids[1], ids[0]]
    assert runs.count() == 3
    assert [run.id for run in runs.list(project_slug="second")] == [other.id]
    assert runs.list(project_slug="second")[0].project_name == "Second Project"
    assert [run.id for run in runs.list(states={RunState.FAILED})] == [ids[0]]
    assert runs.count(project_slug="demo", states={RunState.QUEUED}) == 1
    assert [run.id for run in runs.list(limit=1, offset=1)] == [ids[1]]
    assert runs.latest_for_issue("demo", 84).id == ids[0]
    assert runs.latest_for_issue("demo", 999) is None
    assert runs.get(12345) is None


# ---------------------------------------------------------------- proposals


def test_saving_a_proposal_stores_the_issue_snapshot(db, store, fake_github):
    outcome = make_outcome(fake_github)
    saved = store.save("demo", outcome.proposal, issue=outcome.issue, raw_output=outcome.raw_output, run_id=7)
    assert saved.analysis_status == "current" and saved.run_id == 7
    assert saved.approval_status == "pending"

    loaded = store.latest("demo", 84)
    assert loaded == saved
    assert loaded.content_hash == outcome.proposal.content_hash  # status fields are not part of the hash
    assert store.raw_output(saved.proposal_id) == outcome.raw_output
    with db.session() as session:
        snapshot = session.scalar(select(IssueSnapshotRow))
        assert (snapshot.issue_number, snapshot.title, snapshot.body) == (84, outcome.issue.title, outcome.issue.body)
        assert snapshot.body_hash == outcome.issue.body_hash
        assert snapshot.labels == ["enhancement"]


def test_new_analysis_supersedes_the_previous_one(db, store, fake_github):
    first = store.save("demo", make_outcome(fake_github).proposal)
    second = store.save("demo", make_outcome(fake_github).proposal)

    assert store.latest("demo", 84).proposal_id == second.proposal_id
    history = store.history("demo", 84)
    assert [item.proposal_id for item in history] == [second.proposal_id, first.proposal_id]
    assert [item.analysis_status for item in history] == ["current", "superseded"]
    assert store.get("demo", first.proposal_id).is_current is False
    assert list(store.latest_by_issue("demo")) == [84]
    with db.session() as session:
        assert session.scalar(select(func.count(ProposalRow.id))) == 2
        assert set(session.scalars(select(ProposalRow.approval_status))) == {"pending"}


def test_proposals_are_scoped_to_their_project(store, fake_github):
    saved = store.save("demo", make_outcome(fake_github).proposal)
    assert store.get("second", saved.proposal_id) is None
    assert store.latest("second", 84) is None
    assert store.latest_by_issue("second") == {}


# ---------------------------------------------------------------- execution service


@pytest.fixture
def execution_for(runs, store, fake_github):
    def build(llm):
        return ExecutionService(AnalysisService(fake_github, llm, max_attempts=2), runs, store)

    return build


def test_successful_execution_links_run_and_proposal(execution_for, store):
    run = execution_for(FakeLLMProvider()).analyze_now(DEMO, 84)
    assert run.state is RunState.SUCCEEDED
    assert run.issue_title == "Replace lateral obstacles with jump obstacles"
    assert run.attempts == 1 and run.progress is None
    proposal = store.latest("demo", 84)
    assert run.proposal_id == proposal.proposal_id
    assert proposal.run_id == run.id


def test_llm_failure_is_recorded_with_code_and_no_proposal(execution_for, store):
    llm = FakeLLMProvider([LLMError("Could not connect to Ollama.", code="LLM_UNAVAILABLE")])
    run = execution_for(llm).analyze_now(DEMO, 84)
    assert run.state is RunState.FAILED
    assert (run.error_code, run.error_message) == ("LLM_UNAVAILABLE", "Could not connect to Ollama.")
    assert "ollama serve" in run.failure.info.guidance
    assert run.proposal_id is None
    assert store.latest("demo", 84) is None


def test_invalid_model_output_keeps_the_raw_response(execution_for):
    run = execution_for(FakeLLMProvider(["not json", '{"still": "wrong"}'])).analyze_now(DEMO, 84)
    assert run.state is RunState.FAILED
    assert run.error_code == "LLM_INVALID_OUTPUT"
    assert run.attempts == 2
    assert "still" in run.raw_output


def test_unexpected_crash_never_leaves_a_run_running(execution_for):
    run = execution_for(FakeLLMProvider([RuntimeError("boom")])).analyze_now(DEMO, 84)
    assert run.state is RunState.FAILED
    assert run.error_code == "INTERNAL_ERROR"
    assert "RuntimeError" in run.error_message


def test_github_failure_is_recorded(execution_for, fake_github):
    run = execution_for(FakeLLMProvider()).analyze_now(DEMO, 404)
    assert run.state is RunState.FAILED
    assert run.error_code == "GITHUB_NOT_FOUND"


def test_recover_interrupted_reports_count(execution_for, runs):
    service = execution_for(FakeLLMProvider())
    service.create_run(DEMO, 84)
    assert service.recover_interrupted() == 1
    assert runs.latest_for_issue("demo", 84).state is RunState.INTERRUPTED
