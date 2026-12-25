"""Engine, sessions, schema creation and migrations for the local SQLite database."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from sqlalchemy import create_engine, event, inspect
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from ..config import ConfigError
from ..logging_setup import get_logger
from .migrations import LATEST_VERSION, apply_migrations, backup_database
from .models import Base

log = get_logger("db")

# Increase together with a new step in app/db/migrations.py.
SCHEMA_VERSION = LATEST_VERSION


def _apply_pragmas(dbapi_connection, _record) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.close()


class Database:
    def __init__(self, url: str) -> None:
        if not url.startswith("sqlite:///"):
            raise ConfigError("FACTORY_DATABASE_URL must be a SQLite URL such as sqlite:///C:/path/factory.db.")
        self.url = url
        self.engine: Engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})
        event.listen(self.engine, "connect", _apply_pragmas)
        self._sessions = sessionmaker(self.engine, expire_on_commit=False)

    @property
    def location(self) -> str:
        return self.url.removeprefix("sqlite:///")

    @contextmanager
    def session(self) -> Iterator[Session]:
        """A short-lived session wrapped in a transaction (committed on success, rolled back on error)."""
        with self._sessions() as session, session.begin():
            yield session

    def init_schema(self) -> Path | None:
        """Create a new database or migrate an existing one. Returns the backup file when a migration ran."""
        with self.engine.connect() as connection:
            version = connection.exec_driver_sql("PRAGMA user_version").scalar() or 0
            has_tables = bool(inspect(connection).get_table_names())
        if has_tables and version > SCHEMA_VERSION:
            raise ConfigError(
                f"The database at {self.location} uses schema version {version}, which is newer than this Factory "
                f"version supports ({SCHEMA_VERSION}). Update the Factory, or restore a backup from the backups "
                "folder next to the database."
            )
        if has_tables and version < 1:
            raise ConfigError(f"The database at {self.location} has no schema version, so it cannot be migrated "
                              "safely. Move it aside to let the Factory create a new one.")
        backup = None
        if has_tables and version < SCHEMA_VERSION:
            path = Path(self.location)
            if path.is_file():
                backup = backup_database(path, version)
                log.info("Backed up the database to %s before migrating it", backup)
            with self.engine.begin() as connection:
                apply_migrations(connection, version)
                connection.exec_driver_sql(f"PRAGMA user_version = {SCHEMA_VERSION}")
            log.info("Migrated database schema from version %d to %d", version, SCHEMA_VERSION)
        with self.engine.begin() as connection:
            Base.metadata.create_all(connection)
            if not has_tables:
                connection.exec_driver_sql(f"PRAGMA user_version = {SCHEMA_VERSION}")
                log.info("Created database schema version %d at %s", SCHEMA_VERSION, self.location)
        return backup

    def dispose(self) -> None:
        self.engine.dispose()
