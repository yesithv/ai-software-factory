"""Engine, sessions and schema initialization for the local SQLite database."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, event, inspect
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from ..config import ConfigError
from ..logging_setup import get_logger
from .models import Base

log = get_logger("db")

# Increase when the table layout changes. v0.1 has no migrations: a mismatch asks for a reset.
SCHEMA_VERSION = 1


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

    def init_schema(self) -> None:
        with self.engine.begin() as connection:
            version = connection.exec_driver_sql("PRAGMA user_version").scalar() or 0
            has_tables = bool(inspect(connection).get_table_names())
            if has_tables and version != SCHEMA_VERSION:
                raise ConfigError(
                    f"The database at {self.location} uses schema version {version}, but this Factory version "
                    f"expects version {SCHEMA_VERSION}. Back up the file, then delete it to let the Factory create "
                    "a new one (stored analyses and execution history will be lost)."
                )
            Base.metadata.create_all(connection)
            if not has_tables:
                connection.exec_driver_sql(f"PRAGMA user_version = {SCHEMA_VERSION}")
                log.info("Created database schema version %d at %s", SCHEMA_VERSION, self.location)

    def dispose(self) -> None:
        self.engine.dispose()
