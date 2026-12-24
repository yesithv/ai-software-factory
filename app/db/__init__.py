"""SQLite persistence (SQLAlchemy 2.x).

Schema changes are handled simply in v0.1: `create_all` plus a `PRAGMA user_version` check. If the
version does not match, the Factory refuses to start and explains how to reset the database.
"""
