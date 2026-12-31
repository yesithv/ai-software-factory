"""Schema migrations v1 -> v2 -> ... -> v7 against a database created by the v0.1.0 code."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy.exc import DatabaseError, IntegrityError

from app import create_app
from app.config import Settings
from app.db.approvals import SqlApprovalStore
from app.db.database import SCHEMA_VERSION, Database
from app.db.evidence import SqlEvidenceStore
from app.db.migrations import (migrate_1_to_2, migrate_2_to_3, migrate_3_to_4, migrate_4_to_5, migrate_5_to_6,
                               migrate_6_to_7, migrate_7_to_8, migrate_8_to_9)
from app.db.development import SqlDevelopmentStore
from app.db.stage_models import SqlStageModelStore
from app.db.projects import SqlProjectRepository
from app.db.promotions import SqlPromotionStore
from app.db.proposals import SqlProposalStore
from app.db.pull_requests import SqlPullRequestStore
from app.db.runs import DuplicateRunError, RunRepository
from app.domain.states import KIND_DEVELOPMENT, RunState
from app.schemas.approval import ApprovalDecision
from app.schemas.evidence import EvidenceCandidate, EvidenceCheck
from tests.conftest import FakeGitHubReader, FakeLLMProvider, make_issue

FIXTURE = Path(__file__).parent / "fixtures" / "db" / "factory_v0.1.sql"
TABLES = ("projects", "issue_snapshots", "proposals", "runs")
NOW = datetime(2026, 12, 25, tzinfo=timezone.utc)


def v01_database(folder: Path) -> Path:
    path = folder / "factory.db"
    connection = sqlite3.connect(path)
    connection.executescript(FIXTURE.read_text(encoding="utf-8"))
    connection.close()
    return path


def snapshot(path: Path) -> dict:
    connection = sqlite3.connect(path)
    try:
        return {
            "version": connection.execute("PRAGMA user_version").fetchone()[0],
            "counts": {t: connection.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES},
            "proposals": connection.execute("SELECT id, payload, raw_output, analysis_status FROM proposals "
                                            "ORDER BY id").fetchall(),
            "runs": connection.execute("SELECT * FROM runs ORDER BY id").fetchall(),
            "snapshots": connection.execute("SELECT * FROM issue_snapshots ORDER BY id").fetchall(),
            "tables": {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")},
        }
    finally:
        connection.close()


@pytest.fixture
def migrated(tmp_path):
    path = v01_database(tmp_path)
    before = snapshot(path)
    db = Database(f"sqlite:///{path.as_posix()}")
    backup = db.init_schema()
    yield path, db, before, backup
    db.dispose()


def test_fixture_is_a_v01_database():
    connection = sqlite3.connect(":memory:")
    connection.executescript(FIXTURE.read_text(encoding="utf-8"))
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
    assert connection.execute("SELECT count(*) FROM proposals").fetchone()[0] == 3


def test_migration_preserves_every_v01_row_and_backs_up_first(migrated):
    path, db, before, backup = migrated
    after = snapshot(path)
    assert before["version"] == 1 and after["version"] == SCHEMA_VERSION == 9
    assert after["counts"] == before["counts"] == {"projects": 2, "issue_snapshots": 3, "proposals": 3, "runs": 5}
    assert after["proposals"] == before["proposals"]  # payloads byte-for-byte identical
    assert after["runs"] == before["runs"] and after["snapshots"] == before["snapshots"]
    assert {"evidence_checks", "evidence_candidates", "approval_decisions"} <= after["tables"]
    assert backup is not None and backup.parent == path.parent / "backups" and backup.name.startswith("factory.v1.")
    copy = snapshot(backup)
    assert copy["version"] == 1 and copy["counts"] == before["counts"] and copy["proposals"] == before["proposals"]


def test_projects_get_default_field_names(migrated):
    _, db, _, _ = migrated
    project = SqlProjectRepository(db).get("run-for-win")
    assert (project.project_status_field, project.project_approval_type_field,
            project.project_approval_decision_field) == ("Status", "Approval Type", "Approval Decision")


def test_migration_is_idempotent_and_runs_once(migrated):
    path, db, _, _ = migrated
    assert db.init_schema() is None  # nothing to migrate, no second backup
    assert len(list((path.parent / "backups").iterdir())) == 1
    assert snapshot(path)["version"] == SCHEMA_VERSION


def test_an_interrupted_migration_is_completed_at_the_next_start(tmp_path):
    path = v01_database(tmp_path)
    db = Database(f"sqlite:///{path.as_posix()}")
    with db.engine.begin() as connection:
        migrate_1_to_2(connection)  # steps applied, but user_version still 1 (as if the process had stopped)
    assert snapshot(path)["version"] == 1
    db.init_schema()
    assert snapshot(path)["version"] == SCHEMA_VERSION
    with db.engine.connect() as connection:
        columns = [row[1] for row in connection.exec_driver_sql("PRAGMA table_info(projects)")]
    assert columns.count("project_status_field") == 1
    db.dispose()


def test_old_proposals_still_load_unchanged(migrated):
    _, db, before, _ = migrated
    store = SqlProposalStore(db)
    current = store.latest("run-for-win", 84)
    assert current.prompt_version == "issue-analysis/v1" and current.constraint_conflicts
    history = store.history("run-for-win", 84)
    assert [p.is_current for p in history] == [True, False]  # the current proposal first, then the superseded one
    assert {p.proposal_id for p in history} <= {row[0] for row in before["proposals"]}
    synthetic = store.latest("synthetic", 204)
    assert [ref.number for ref in synthetic.duplicate_candidates] == [203]


def test_old_proposals_render_with_their_original_related_work(migrated, tmp_path):
    path, db, _, _ = migrated
    db.dispose()
    settings = Settings(instance_path=tmp_path / "instance", projects_file=tmp_path / "none.json",
                        database_url=f"sqlite:///{path.as_posix()}", secret_key="k", start_worker=False, testing=True)
    github = FakeGitHubReader([make_issue(204, "Add a dark theme to Settings",
                                          "Please add a dark theme toggle in Settings. The rest of the app can stay "
                                          "light for now.", repository="example/synthetic-app")])
    app = create_app(settings, github_reader=github, llm_provider=FakeLLMProvider())
    try:
        client = app.test_client()
        client.post("/projects/activate", data={"slug": "synthetic", "csrf_token": _csrf(client)})
        html = client.get("/issues/204").get_data(as_text=True)
        assert "Add a dark theme toggle in Settings, allowing the rest of the app to stay light for now." in html
        assert "Possible duplicates" in html and "#203" in html
    finally:
        app.extensions["factory"].close()


def _csrf(client) -> str:
    from tests.conftest import set_csrf
    return set_csrf(client)


# ---------------------------------------------------------------- Evidence Check records


def evidence_check(**updates) -> EvidenceCheck:
    candidate = EvidenceCandidate(number=79, kind="pr", title="Fix power-ups", state="closed", merged_at=NOW,
                                  url="https://github.com/yesithv/lego-custom-character/pull/79", sources=["timeline"],
                                  retrieved_at=NOW, sent_to_model=True, relation="possibly_resolved_by",
                                  reason="Merged fix.", validation_flags=[])
    data = dict(project_slug="run-for-win", repository="yesithv/lego-custom-character", issue_number=78,
                status="complete", candidates=[candidate], started_at=NOW, finished_at=NOW)
    return EvidenceCheck(**{**data, **updates})


def test_evidence_checks_are_immutable_and_a_rerun_adds_a_record(migrated):
    _, db, _, _ = migrated
    store = SqlEvidenceStore(db)
    issue = make_issue(78, "Comodines distintos", "Body", repository="yesithv/lego-custom-character", state="closed")
    first = store.save("run-for-win", evidence_check(), issue=issue)
    second = store.save("run-for-win", evidence_check(status="partial", error_code="LLM_UNAVAILABLE"), issue=issue)
    assert second.id > first.id
    assert store.latest("run-for-win", 78).id == second.id
    assert [s.id for s in store.history("run-for-win", 78)] == [second.id, first.id]
    loaded = store.get("run-for-win", first.id)
    assert loaded.candidates[0].relation == "possibly_resolved_by" and loaded.candidates[0].is_merged_pr
    for statement in ("UPDATE evidence_checks SET status = 'failed'", "DELETE FROM evidence_checks",
                      "UPDATE evidence_candidates SET relation = 'not_related'", "DELETE FROM evidence_candidates"):
        with pytest.raises(DatabaseError, match="immutable"):
            with db.engine.begin() as connection:
                connection.exec_driver_sql(statement)
    assert store.get("run-for-win", first.id).status == "complete"


# ---------------------------------------------------------------- v2 -> v3 (Slice 7, approval decisions)


def v02_database(folder: Path) -> Path:
    """A schema version 2 database (as Slice 6 left it) with an Evidence Check record."""
    path = v01_database(folder)
    db = Database(f"sqlite:///{path.as_posix()}")
    with db.engine.begin() as connection:
        migrate_1_to_2(connection)
        connection.exec_driver_sql("PRAGMA user_version = 2")
    SqlEvidenceStore(db).save("run-for-win", evidence_check())
    db.dispose()
    return path


def test_migration_2_to_3_backs_up_first_and_keeps_every_row(tmp_path):
    path = v02_database(tmp_path)
    before = snapshot(path)
    evidence_before = _rows(path, "evidence_checks")
    db = Database(f"sqlite:///{path.as_posix()}")
    backup = db.init_schema()
    after = snapshot(path)
    assert (before["version"], after["version"]) == (2, SCHEMA_VERSION) and "approval_decisions" not in before["tables"]
    assert "approval_decisions" in after["tables"]
    for key in ("counts", "proposals", "runs", "snapshots"):
        assert after[key] == before[key], key
    assert _rows(path, "evidence_checks") == evidence_before
    assert backup is not None and backup.name.startswith("factory.v2.") and snapshot(backup)["version"] == 2
    assert "approval_decisions" not in snapshot(backup)["tables"]

    assert db.init_schema() is None  # idempotent: nothing left to migrate, no second backup
    with db.engine.begin() as connection:
        migrate_2_to_3(connection)  # re-running the step changes nothing
    assert len(list((path.parent / "backups").iterdir())) == 1
    SqlApprovalStore(db).add("run-for-win", [ApprovalDecision(
        issue_number=84, approval_hash="abc123def456", decision="approved", actor_login="yesithv", comment_id=1,
        comment_url="https://github.com/x/y/issues/84#issuecomment-1", comment_created_at=NOW, verified_at=NOW,
        result="ignored", reason="unknown_hash")])
    for statement in ("UPDATE approval_decisions SET result = 'accepted'", "DELETE FROM approval_decisions"):
        with pytest.raises(DatabaseError, match="immutable"):
            with db.engine.begin() as connection:
                connection.exec_driver_sql(statement)
    db.dispose()


def _rows(path: Path, table: str) -> list:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
    finally:
        connection.close()


# ---------------------------------------------------------------- v3 -> v4 (Slice 8, development runs)


def _index_sql(path: Path, name: str) -> str | None:
    connection = sqlite3.connect(path)
    try:
        row = connection.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone()
        return row[0] if row else None
    finally:
        connection.close()


def test_migration_3_to_4_adds_development_runs_and_rebuilds_the_active_run_indexes(tmp_path):
    path = v02_database(tmp_path)
    db = Database(f"sqlite:///{path.as_posix()}")
    with db.engine.begin() as connection:
        migrate_2_to_3(connection)
        connection.exec_driver_sql("PRAGMA user_version = 3")
    db.dispose()
    before = snapshot(path)
    assert "agent_running" not in _index_sql(path, "ux_runs_one_active_per_issue")

    db = Database(f"sqlite:///{path.as_posix()}")
    backup = db.init_schema()
    after = snapshot(path)
    assert (before["version"], after["version"]) == (3, SCHEMA_VERSION)
    assert "development_runs" not in before["tables"] and "development_runs" in after["tables"]
    for key in ("counts", "proposals", "runs", "snapshots"):
        assert after[key] == before[key], key
    assert backup is not None and backup.name.startswith("factory.v3.") and snapshot(backup)["version"] == 3
    assert "agent_running" in _index_sql(path, "ux_runs_one_active_per_issue")
    assert "kind = 'development'" in _index_sql(path, "ux_runs_one_active_development")

    assert db.init_schema() is None  # idempotent: nothing left to migrate, no second backup
    with db.engine.begin() as connection:
        migrate_3_to_4(connection)  # re-running the step changes nothing
    assert len(list((path.parent / "backups").iterdir())) == 1

    runs = RunRepository(db)
    first = runs.create("run-for-win", 84, provider="copilot-cli", model="CLI default",
                        prompt_version="coding-task/v1", kind=KIND_DEVELOPMENT)
    runs.advance(first.id, RunState.PREPARING_WORKSPACE)
    with pytest.raises(DuplicateRunError):  # one development run at a time, even for another Issue
        runs.create("run-for-win", 86, provider="copilot-cli", model="CLI default",
                    prompt_version="coding-task/v1", kind=KIND_DEVELOPMENT)
    runs.create("run-for-win", 84, provider="ollama", model="m", prompt_version="v")  # other kinds still run
    db.dispose()


# ---------------------------------------------------------------- v4 -> v5 (Slice 8 follow-up, feedback rounds)

FEEDBACK_COLUMNS = ("parent_run_id", "feedback", "feedback_round")
# development_runs exactly as Slice 8 (schema version 4) created it, before the feedback columns existed.
V4_DEVELOPMENT_RUNS = """CREATE TABLE development_runs (
    run_id INTEGER NOT NULL PRIMARY KEY REFERENCES runs (id), proposal_id VARCHAR(32) NOT NULL REFERENCES proposals (id),
    approval_hash VARCHAR(64) NOT NULL, approval_comment_url VARCHAR(300), base_branch VARCHAR(100) NOT NULL,
    base_sha VARCHAR(64), branch VARCHAR(200), worktree_path TEXT, run_dir TEXT NOT NULL,
    workspace_state VARCHAR(20) NOT NULL, cli_version VARCHAR(60), requested_model VARCHAR(100),
    models_used JSON NOT NULL, ai_credits FLOAT, attempts JSON NOT NULL, checks JSON NOT NULL, warnings JSON NOT NULL,
    guard_failures JSON NOT NULL, changed_files JSON NOT NULL, lines_added INTEGER NOT NULL,
    lines_removed INTEGER NOT NULL, diff_sha256 VARCHAR(64), agent_pid INTEGER, created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL)"""


def _development_columns(path: Path) -> list[str]:
    connection = sqlite3.connect(path)
    try:
        return [row[1] for row in connection.execute("PRAGMA table_info(development_runs)")]
    finally:
        connection.close()


def v04_database(folder: Path) -> Path:
    """A schema version 4 database as Slice 8 created it, with one development run."""
    path = v02_database(folder)
    db = Database(f"sqlite:///{path.as_posix()}")
    with db.engine.begin() as connection:
        migrate_2_to_3(connection)
        connection.exec_driver_sql(V4_DEVELOPMENT_RUNS)
        migrate_3_to_4(connection)  # keeps the existing table and rebuilds the active-run indexes
        connection.exec_driver_sql("PRAGMA user_version = 4")
        connection.exec_driver_sql(
            "INSERT INTO development_runs (run_id, proposal_id, approval_hash, base_branch, run_dir, workspace_state, "
            "models_used, attempts, checks, warnings, guard_failures, changed_files, lines_added, lines_removed, "
            "created_at, updated_at) SELECT 1, id, 'abcdef123456', 'dev', 'C:/w/runs/r1', 'present', '[]', '[]', "
            "'[]', '[]', '[]', '[]', 3, 1, '2026-12-26 10:00:00', '2026-12-26 10:00:00' FROM proposals LIMIT 1")
    db.dispose()
    return path


def test_migration_4_to_5_adds_the_feedback_columns_and_keeps_development_runs(tmp_path):
    path = v04_database(tmp_path)
    assert not set(FEEDBACK_COLUMNS) & set(_development_columns(path))
    before = _rows(path, "runs"), _development_rows(path)
    db = Database(f"sqlite:///{path.as_posix()}")
    backup = db.init_schema()
    assert snapshot(path)["version"] == SCHEMA_VERSION
    assert set(FEEDBACK_COLUMNS) <= set(_development_columns(path))
    assert backup is not None and backup.name.startswith("factory.v4.")
    after_rows = _development_rows(path)
    assert _rows(path, "runs") == before[0] and [row[:-3] for row in after_rows] == before[1]
    assert [row[-3:] for row in after_rows] == [(None, None, 0)]  # existing runs are first implementations

    assert db.init_schema() is None  # idempotent
    with db.engine.begin() as connection:
        migrate_4_to_5(connection)
    assert _development_columns(path).count("feedback") == 1
    db.dispose()


def _development_rows(path: Path) -> list:
    """Development runs without the column that version 8 adds, so rows before and after a migration compare equal."""
    names = ", ".join(name for name in _development_columns(path) if name != "estimated_cost_usd")
    connection = sqlite3.connect(path)
    try:
        return connection.execute(f"SELECT {names} FROM development_runs ORDER BY run_id").fetchall()
    finally:
        connection.close()


# ---------------------------------------------------------------- v5 -> v6 (Slice 9, pull requests)


def v05_database(folder: Path) -> Path:
    """A schema version 5 database (the latest before Slice 9), with one development run."""
    path = v04_database(folder)
    db = Database(f"sqlite:///{path.as_posix()}")
    with db.engine.begin() as connection:
        migrate_4_to_5(connection)
        connection.exec_driver_sql("PRAGMA user_version = 5")
    db.dispose()
    return path


def test_migration_5_to_6_adds_pull_requests_and_the_dev_site_url(tmp_path):
    path = v05_database(tmp_path)
    before, development_before = snapshot(path), _development_rows(path)
    assert "pull_requests" not in before["tables"]
    db = Database(f"sqlite:///{path.as_posix()}")
    backup = db.init_schema()
    after = snapshot(path)
    assert (before["version"], after["version"]) == (5, SCHEMA_VERSION)
    for key in ("counts", "proposals", "runs", "snapshots"):
        assert after[key] == before[key], key
    assert _development_rows(path) == development_before
    assert "pull_requests" in after["tables"]
    assert backup is not None and backup.name.startswith("factory.v5.") and snapshot(backup)["version"] == 5
    projects = SqlProjectRepository(db)
    assert projects.get("run-for-win").dev_site_url == "https://yesithv.github.io/lego-custom-character/dev/"
    assert projects.get("synthetic").dev_site_url is None

    assert db.init_schema() is None  # idempotent
    with db.engine.begin() as connection:
        migrate_5_to_6(connection)
    connection = sqlite3.connect(path)
    try:
        assert [row[1] for row in connection.execute("PRAGMA table_info(projects)")].count("dev_site_url") == 1
    finally:
        connection.close()

    store = SqlPullRequestStore(db)
    common = {"development_run_id": 1, "approval_hash": "abcdef123456", "branch": "factory/issue-84-abcdef12",
              "base_branch": "dev", "base_sha": "a" * 40, "diff_sha256": "b" * 64, "title": "Title (#84)"}
    store.create(1, **common)
    store.update(1, number=7, url="https://github.com/o/r/pull/7", result="opened")
    assert store.recorded_for(1).number == 7
    store.create(2, **common)
    with pytest.raises(IntegrityError):  # at most one recorded pull request per development run
        store.update(2, number=8)
    db.dispose()


# ---------------------------------------------------------------- v6 -> v7 (Slice 10, promotions)


def v06_database(folder: Path) -> Path:
    """A schema version 6 database (v0.3.0, the latest before Slice 10) with a pull request merged into dev."""
    path = v05_database(folder)
    db = Database(f"sqlite:///{path.as_posix()}")
    with db.engine.begin() as connection:
        migrate_5_to_6(connection)
        connection.exec_driver_sql("PRAGMA user_version = 6")
        connection.exec_driver_sql(
            "INSERT INTO runs (project_id, issue_number, issue_title, kind, \"trigger\", state, provider, model, "
            "prompt_version, queued_at, attempts, warnings_count) SELECT id, 94, 'Ajustar el íconos', 'pull_request', "
            "'manual', 'succeeded', 'github-app', 'factory-bot[bot]', 'pull-request/v1', '2026-12-28 10:00:00', 1, 0 "
            "FROM projects WHERE slug = 'run-for-win'")
        connection.exec_driver_sql(
            "INSERT INTO pull_requests (run_id, development_run_id, approval_hash, branch, base_branch, base_sha, "
            "diff_sha256, title, result, number, url, pushed, state, check_runs, warnings, created_at, updated_at) "
            "SELECT max(id), 1, 'd30b734c', 'factory/issue-94-d30b734c', 'dev', 'aaaa', 'bbbb', "
            "'Ajustar el íconos (#94)', 'opened', 95, 'https://github.com/o/r/pull/95', 1, 'merged', '[]', '[]', "
            "'2026-12-28 10:00:00', '2026-12-28 11:00:00' FROM runs")
    db.dispose()
    return path


def _pull_request_rows(path: Path) -> list:
    connection = sqlite3.connect(path)
    try:
        return connection.execute("SELECT * FROM pull_requests ORDER BY run_id").fetchall()
    finally:
        connection.close()


def test_migration_6_to_7_adds_promotions_and_the_production_site_url(tmp_path):
    path = v06_database(tmp_path)
    before, pull_requests_before = snapshot(path), _pull_request_rows(path)
    assert before["version"] == 6 and "promotions" not in before["tables"] and len(pull_requests_before) == 1
    db = Database(f"sqlite:///{path.as_posix()}")
    backup = db.init_schema()
    after = snapshot(path)
    assert after["version"] == SCHEMA_VERSION
    for key in ("counts", "proposals", "runs", "snapshots"):
        assert after[key] == before[key], key
    assert _pull_request_rows(path) == pull_requests_before and _development_rows(path)
    assert "promotions" in after["tables"]
    assert backup is not None and backup.name.startswith("factory.v6.") and snapshot(backup)["version"] == 6
    projects = SqlProjectRepository(db)
    assert projects.get("run-for-win").stable_site_url == "https://yesithv.github.io/lego-custom-character/"
    assert projects.get("run-for-win").dev_site_url == "https://yesithv.github.io/lego-custom-character/dev/"
    assert projects.get("synthetic").stable_site_url is None
    assert [(issue, record.number) for issue, record in SqlPullRequestStore(db).merged_into("run-for-win", "dev")] == [
        (94, 95)]

    assert db.init_schema() is None  # idempotent
    with db.engine.begin() as connection:
        migrate_6_to_7(connection)
    connection = sqlite3.connect(path)
    try:
        assert [row[1] for row in connection.execute("PRAGMA table_info(projects)")].count("stable_site_url") == 1
    finally:
        connection.close()

    runs = RunRepository(db)
    run = runs.start(runs.create("run-for-win", 0, provider="github-app", model="factory-bot[bot]",
                                 prompt_version="promotion/v1", kind="promotion").id)
    store = SqlPromotionStore(db)
    store.create(run.id, dev_branch="dev", stable_branch="main", head_sha="c" * 40, title="Promote dev to main",
                 closing_issues=[94], issue_titles={94: "Ajustar el íconos"})
    with pytest.raises(DuplicateRunError):  # one active promotion per project
        runs.create("run-for-win", 0, provider="github-app", model="m", prompt_version="promotion/v1",
                    kind="promotion")
    assert store.latest("run-for-win") is None  # nothing recorded until GitHub returns a number
    store.update(run.id, number=96, url="https://github.com/o/r/pull/96", state="open", issue_states={94: "open"})
    recorded = store.latest("run-for-win")
    assert (recorded.number, recorded.closing_issues, recorded.issue_title(94)) == (96, [94], "Ajustar el íconos")
    assert recorded.issue_state_label(94) == ("Still open", "warning")
    assert store.open_for("run-for-win").number == 96 and store.recorded_by_number("run-for-win", 96) is not None
    assert store.open_for("synthetic") is None
    db.dispose()


# ---------------------------------------------------------------- v7 -> v9 (Claude Code's cost estimate, models by stage)


def test_migrations_7_to_9_add_the_estimated_cost_and_the_stage_models(tmp_path):
    path = v06_database(tmp_path)
    db = Database(f"sqlite:///{path.as_posix()}")
    with db.engine.begin() as connection:
        migrate_6_to_7(connection)
        connection.exec_driver_sql("PRAGMA user_version = 7")
    before = _rows(path, "runs"), _development_rows(path)
    assert "estimated_cost_usd" not in _development_columns(path)
    backup = db.init_schema()
    assert backup is not None and backup.name.startswith("factory.v7.") and snapshot(backup)["version"] == 7
    assert snapshot(path)["version"] == SCHEMA_VERSION
    assert (_rows(path, "runs"), _development_rows(path)) == before
    assert SqlDevelopmentStore(db).get(1).estimated_cost_usd is None

    assert db.init_schema() is None  # idempotent
    with db.engine.begin() as connection:
        migrate_7_to_8(connection)
        migrate_8_to_9(connection)
    assert _development_columns(path).count("estimated_cost_usd") == 1
    assert SqlStageModelStore(db).get("analysis") is None
    db.dispose()
