"""Offline fixtures for Batches 5.7/5.8 (not a test module). OWNER: Tarang.

A REAL control plane (api.control_plane on the SQLite control database of api/tests/control_sqlite.py) with an
account, a workspace, a membership and a selected session; and a workspace SqlStore on a SQLite database ATTACHED
under the workspace schema's name, so the store's own mapped connections (schema_translate_map) and the hosted tables
are exercised as in production. PostgreSQL-only behaviour (row-lock conflicts, NOWAIT/lock_timeout, SKIP LOCKED,
advisory locks, privileges) is covered by api/tests/test_hosted_pg.py.
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from sqlalchemy import create_engine, event, insert
from sqlalchemy.dialects import sqlite as sqlite_d

import api.control_plane as cp
import api.workspace_context as wc
from api.store_sql import SqlStore, WorkspaceSchema, parties
from api.tests.control_sqlite import Clock, control_engines
from shared.models import Party, PartyType

WS_A, WS_B = WorkspaceSchema("ws_aaaaaaaaaaaaaaaa"), WorkspaceSchema("ws_bbbbbbbbbbbbbbbb")
FAKE_HASH = "$argon2id$v=19$m=19456,t=2,p=1$" + "A" * 22 + "$" + "B" * 43
OWNER_ID, MEMBER_ID = "usr_" + "1" * 32, "usr_" + "2" * 32
OWNER_KEY, MEMBER_KEY = "1" * 64, "2" * 64
OWNER_PHONE = "919800000001"
SUPPLIER_PHONE = "919812345678"


def workspace_store(directory: Path, ws: WorkspaceSchema) -> SqlStore:
    """A workspace SqlStore on SQLite: the schema name is an ATTACHED database, so the store's translate-mapped
    statements address it exactly as they address a PostgreSQL schema. Tables are created like provisioning does."""
    main, attached = directory / f"{ws.name}_main.sqlite", directory / f"{ws.name}.sqlite"
    engine = create_engine(f"sqlite:///{main.as_posix()}", connect_args={"check_same_thread": False, "timeout": 30})

    @event.listens_for(engine, "connect")
    def _attach(dbapi, _record):
        dbapi.execute(f"ATTACH DATABASE '{attached.as_posix()}' AS {ws.name}")

    store = SqlStore._detached(ws)  # noqa: SLF001 - then given this engine (the test stand-in for for_workspace)
    store.engine, store._insert, store._owner_phone = engine, sqlite_d.insert, OWNER_PHONE
    with store._write() as c:  # noqa: SLF001
        store._initialise_in(c)  # noqa: SLF001 - legacy tables + the hosted-only tables (workspace store)
    return store


class Desk:
    """One business (or trial) workspace with an owner (and optionally a member), both with selected sessions."""

    def __init__(self, tmp_path: Path, *, kind: str = "business", unit_name: str = "Alpha Fab"):
        self.path = tmp_path
        self.control, self.admin = control_engines(tmp_path)
        self.clock = Clock()
        self.cp = cp.ControlPlane(self.control)
        self.adm = cp.ControlAdmin(self.admin, clock=self.clock)
        self.kind = kind
        self.adm.register_workspace("wsA", WS_A, kind=kind, unit_name=unit_name, owner_phone=OWNER_PHONE)
        self.store = workspace_store(tmp_path, WS_A)
        self._account(OWNER_ID, "asha", OWNER_KEY, wc.OWNER)

    def _account(self, user_id: str, username: str, key: str, role: str) -> None:
        self.adm.create_user(user_id, username, FAKE_HASH)
        self.adm.add_membership(username, "wsA", role)
        user = self.cp.user_for_login(username)
        self.cp.issue_session(user=user, session_key=key, now=self.clock(), idle=timedelta(hours=8),
                              absolute=timedelta(days=7), user_bucket=("b" if role == wc.OWNER else "c") * 64)
        assert self.cp.select_workspace(key, user_id, "wsA", self.clock())

    def add_member(self) -> None:
        self._account(MEMBER_ID, "ravi", MEMBER_KEY, wc.MEMBER)

    def scope(self, *, member: bool = False, kind: str | None = None) -> wc.WorkspaceScope:
        p = (wc.Principal(MEMBER_ID, "ravi", "wsA", wc.MEMBER, session_key=MEMBER_KEY) if member
             else wc.Principal(OWNER_ID, "asha", "wsA", wc.OWNER, session_key=OWNER_KEY))
        return wc.WorkspaceScope("wsA", WS_A, self.store, wc.WorkspaceConfig(OWNER_PHONE, "Alpha Fab"), p,
                                 kind or self.kind)

    def add_party(self, party_id: str = "s_1", phone: str = SUPPLIER_PHONE,
                  type_: PartyType = PartyType.supplier) -> Party:
        party = Party(id=party_id, name="Supplier One", type=type_, phone=phone)
        with self.store._write() as c:  # noqa: SLF001
            c.execute(insert(parties).values(**party.model_dump()))
        return party

    def close(self) -> None:
        self.store.engine.dispose()
        self.control.dispose()
        self.admin.dispose()
