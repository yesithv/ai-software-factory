"""Hand-written, ordered and idempotent migrations for the local SQLite database.

`PRAGMA user_version` stores the schema version. Before the first step runs, the database file is copied
with SQLite's online backup API to `<instance>/backups/`. Every step checks what already exists, so a
migration interrupted half-way is simply completed at the next start; `user_version` is raised only after
all steps succeeded. Older Factory versions refuse a newer database instead of changing it.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from sqlalchemy import inspect
from sqlalchemy.engine import Connection

from ..logging_setup import get_logger
from .models import (ApprovalDecisionRow, DevelopmentRunRow, EvidenceCandidateRow, EvidenceCheckRow, PromotionRow,
                     PullRequestRow, RunRow, StageModelRow, immutability_triggers)

log = get_logger("db.migrations")

_PROJECT_COLUMNS = (
    ("project_status_field", "Status"),
    ("project_approval_type_field", "Approval Type"),
    ("project_approval_decision_field", "Approval Decision"),
)


def _columns(connection: Connection, table: str) -> set[str]:
    return {column["name"] for column in inspect(connection).get_columns(table)}


def migrate_1_to_2(connection: Connection) -> None:
    """Slice 6: Evidence Check tables and the GitHub Project field names of each project."""
    existing = _columns(connection, "projects")
    for name, default in _PROJECT_COLUMNS:
        if name not in existing:
            connection.exec_driver_sql(
                f"ALTER TABLE projects ADD COLUMN {name} VARCHAR(100) NOT NULL DEFAULT '{default}'")
    EvidenceCheckRow.__table__.create(connection, checkfirst=True)
    EvidenceCandidateRow.__table__.create(connection, checkfirst=True)
    for table in (EvidenceCheckRow.__table__, EvidenceCandidateRow.__table__):
        for index in table.indexes:
            index.create(connection, checkfirst=True)


def migrate_2_to_3(connection: Connection) -> None:
    """Slice 7: the append-only approval decision log."""
    table = ApprovalDecisionRow.__table__
    table.create(connection, checkfirst=True)
    for index in table.indexes:
        index.create(connection, checkfirst=True)
    for trigger in immutability_triggers(table.name):
        connection.execute(trigger)


def migrate_3_to_4(connection: Connection) -> None:
    """Slice 8: development run details, and active-run indexes that cover the development states."""
    DevelopmentRunRow.__table__.create(connection, checkfirst=True)
    # The per-Issue index existed with a narrower condition (queued/running only), so it is rebuilt.
    connection.exec_driver_sql("DROP INDEX IF EXISTS ux_runs_one_active_per_issue")
    for index in RunRow.__table__.indexes:
        if index.name in {"ux_runs_one_active_per_issue", "ux_runs_one_active_development"}:
            index.create(connection, checkfirst=True)


_FEEDBACK_COLUMNS = (
    ("parent_run_id", "INTEGER REFERENCES runs (id)"),
    ("feedback", "TEXT"),
    ("feedback_round", "INTEGER NOT NULL DEFAULT 0"),
)


def migrate_4_to_5(connection: Connection) -> None:
    """Slice 8 follow-up: feedback rounds link a development run to the earlier run whose worktree it continues."""
    existing = _columns(connection, "development_runs")
    for name, definition in _FEEDBACK_COLUMNS:
        if name not in existing:
            connection.exec_driver_sql(f"ALTER TABLE development_runs ADD COLUMN {name} {definition}")


# The dev site of the first managed project (GitHub Pages deploys its `dev` branch under /dev/). Set once, when the
# column is added; afterwards it is edited on the Projects page.
_KNOWN_DEV_SITES = {"yesithv/lego-custom-character": "https://yesithv.github.io/lego-custom-character/dev/"}


def migrate_5_to_6(connection: Connection) -> None:
    """Slice 9: pull requests opened with the GitHub App, and each project's dev site URL."""
    table = PullRequestRow.__table__
    table.create(connection, checkfirst=True)
    for index in table.indexes:
        index.create(connection, checkfirst=True)
    if "dev_site_url" not in _columns(connection, "projects"):
        connection.exec_driver_sql("ALTER TABLE projects ADD COLUMN dev_site_url VARCHAR(300)")
        for repository, url in _KNOWN_DEV_SITES.items():
            connection.exec_driver_sql("UPDATE projects SET dev_site_url = ? WHERE lower(repository) = ? "
                                       "AND dev_site_url IS NULL", (url, repository))


# The production site of the first managed project (GitHub Pages deploys its stable branch at the root). Set once,
# when the column is added; afterwards it is edited on the Projects page.
_KNOWN_STABLE_SITES = {"yesithv/lego-custom-character": "https://yesithv.github.io/lego-custom-character/"}


def migrate_6_to_7(connection: Connection) -> None:
    """Slice 10: promotion pull requests (development branch to stable branch) and each project's production site."""
    table = PromotionRow.__table__
    table.create(connection, checkfirst=True)
    for index in table.indexes:
        index.create(connection, checkfirst=True)
    if "stable_site_url" not in _columns(connection, "projects"):
        connection.exec_driver_sql("ALTER TABLE projects ADD COLUMN stable_site_url VARCHAR(300)")
        for repository, url in _KNOWN_STABLE_SITES.items():
            connection.exec_driver_sql("UPDATE projects SET stable_site_url = ? WHERE lower(repository) = ? "
                                       "AND stable_site_url IS NULL", (url, repository))


def migrate_7_to_8(connection: Connection) -> None:
    """Claude Code as a coding agent: its cost estimate, kept apart from the Copilot CLI's AI credits."""
    if "estimated_cost_usd" not in _columns(connection, "development_runs"):
        connection.exec_driver_sql("ALTER TABLE development_runs ADD COLUMN estimated_cost_usd FLOAT")


def migrate_8_to_9(connection: Connection) -> None:
    """The provider and model of each stage, chosen in Settings."""
    StageModelRow.__table__.create(connection, checkfirst=True)


MIGRATIONS: dict[int, Callable[[Connection], None]] = {2: migrate_1_to_2, 3: migrate_2_to_3, 4: migrate_3_to_4,
                                                       5: migrate_4_to_5, 6: migrate_5_to_6, 7: migrate_6_to_7,
                                                       8: migrate_7_to_8, 9: migrate_8_to_9}
LATEST_VERSION = max(MIGRATIONS)


def backup_database(path: Path, version: int) -> Path:
    """Copy the database with SQLite's online backup API (safe with WAL) before it is migrated."""
    folder = path.parent / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    target = folder / f"{path.stem}.v{version}.{stamp}{path.suffix or '.db'}"
    source = sqlite3.connect(path)
    try:
        destination = sqlite3.connect(target)
        try:
            source.backup(destination)
        finally:
            destination.close()
    finally:
        source.close()
    return target


def apply_migrations(connection: Connection, current: int) -> list[int]:
    """Run every step above `current`; the caller raises user_version afterwards."""
    applied = []
    for version in sorted(MIGRATIONS):
        if version > current:
            MIGRATIONS[version](connection)
            applied.append(version)
            log.info("Applied database migration to schema version %d", version)
    return applied
