"""Offline control-plane database for tests (Batch 5.4). TEST-ONLY. OWNER: Tarang.

The production control plane is PostgreSQL (api/tests/test_auth_pg.py is its genuine acceptance suite). Offline, the
SAME production SQL (api.control_plane: SQLAlchemy Core, schema-qualified tables, ON CONFLICT DO NOTHING) runs on a
temporary SQLite file ATTACHed as "udyog_control", so the schema qualification is real. Every transaction is BEGIN
IMMEDIATE (the database write lock is taken at BEGIN), so concurrent operations serialise like the PostgreSQL row
locks they stand in for; foreign keys are enforced. What SQLite cannot show (row-level locking, FOR UPDATE, regular-
expression CHECKs, effective privileges, PgBouncer) is covered only by the PostgreSQL suite.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import create_engine, event

from api.control_plane import CONTROL_ENGINE, CONTROL_SCHEMA, _migrate_in, _transaction
from api.store_sql import ADMIN_ENGINE, ENGINE_ROLE_OPTION


def sqlite_engine(directory: Path, role: str):
    main, control = directory / "main.sqlite", directory / "control.sqlite"
    engine = create_engine(f"sqlite:///{main.as_posix()}",
                           connect_args={"check_same_thread": False, "timeout": 30},
                           execution_options={ENGINE_ROLE_OPTION: role})

    @event.listens_for(engine, "connect")
    def _connect(dbapi_conn, _record):
        dbapi_conn.isolation_level = None  # the driver must not open transactions itself: BEGIN IMMEDIATE below
        dbapi_conn.execute(f"ATTACH DATABASE ? AS {CONTROL_SCHEMA}", (str(control),))
        dbapi_conn.execute("PRAGMA foreign_keys = ON")
        dbapi_conn.execute("PRAGMA busy_timeout = 30000")

    @event.listens_for(engine, "begin")
    def _begin(conn):
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


def control_engines(directory: Path, *, migrate: bool = True):
    """(control engine, admin engine) on one fresh SQLite control database; migrated unless migrate=False."""
    control, admin = sqlite_engine(directory, CONTROL_ENGINE), sqlite_engine(directory, ADMIN_ENGINE)
    if migrate:
        with _transaction(admin) as conn:
            assert _migrate_in(conn, datetime.now(timezone.utc)) == "created"
    return control, admin


class Clock:
    """A settable UTC clock for expiry tests (never the real calendar)."""

    def __init__(self, start: datetime = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw) -> datetime:
        self.now += timedelta(**kw)
        return self.now
