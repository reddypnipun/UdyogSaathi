"""Batch 5.4b: the control plane (schema, migrations, directory, repository, admin, privilege evaluation). OFFLINE.
OWNER: Tarang.

System under test: production api.control_plane. Database: a temporary SQLite file attached as udyog_control
(api/tests/control_sqlite.py) running the SAME SQL; PostgreSQL-only behaviour (regex CHECKs, FOR UPDATE row locks,
advisory locks, effective privileges, PgBouncer) is in api/tests/test_auth_pg.py (opt-in).
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta

import pytest
from sqlalchemy import insert, select, text, update
from sqlalchemy.exc import IntegrityError

import api.control_plane as cp
import api.workspace_context as wc
from api.store_sql import ADMIN_ENGINE, RUNTIME_ENGINE, WorkspaceSchema, WrongEngineRole, metadata as store_metadata
from api.tests.control_sqlite import Clock, control_engines, sqlite_engine

WS_A, WS_B = WorkspaceSchema("ws_aaaaaaaaaaaaaaaa"), WorkspaceSchema("ws_bbbbbbbbbbbbbbbb")
FAKE_HASH = "$argon2id$v=19$m=19456,t=2,p=1$" + "A" * 22 + "$" + "B" * 43  # shape only; never verified here
U1 = "usr_" + "1" * 32
U2 = "usr_" + "2" * 32
KEY = lambda n: f"{n:064x}"  # noqa: E731 - a session key (64 hex)


@pytest.fixture
def db(tmp_path):
    control, admin = control_engines(tmp_path)
    clock = Clock()
    ns = type("DB", (), {})()
    ns.control, ns.admin, ns.clock, ns.path = control, admin, clock, tmp_path
    ns.cp = cp.ControlPlane(control)
    ns.adm = cp.ControlAdmin(admin, clock=clock)
    yield ns
    control.dispose()
    admin.dispose()


def _user(db, user_id=U1, username="asha", hash_=FAKE_HASH):
    db.adm.create_user(user_id, username, hash_)
    return db.cp.user_for_login(username)


def _issue(db, user, key, **kw):
    kw.setdefault("now", db.clock())
    return db.cp.issue_session(user=user, session_key=key, idle=timedelta(hours=8), absolute=timedelta(days=7),
                               user_bucket="b" * 64, **kw)


def _state(db, key, now=None):
    return db.cp.session_state(key, now or db.clock(), activity_interval=timedelta(minutes=5),
                               idle=timedelta(hours=8))


# ================================================================ schema
def test_control_tables_live_only_in_the_control_schema_and_never_in_the_store_metadata():
    assert cp.control_metadata.schema == cp.CONTROL_SCHEMA == "udyog_control"
    assert all(t.schema == cp.CONTROL_SCHEMA for t in cp.control_metadata.tables.values())
    assert not set(t.split(".")[-1] for t in cp.control_metadata.tables) & set(store_metadata.tables)
    assert all(t.schema is None for t in store_metadata.tables.values())  # store tables are translate-mapped instead


def test_schema_contract_columns_are_frozen():
    cols = {t.name: tuple(t.columns.keys()) for t in cp.control_metadata.tables.values()}
    assert cols == {
        "control_meta": ("key", "value"),
        "workspaces": ("workspace_id", "schema_name", "kind", "state", "unit_name", "owner_phone", "created_at",
                       "updated_at", "schema_version", "generation", "verification", "city", "gstin", "declared_at",
                       "retired_at"),  # 5.5 (control schema version 2)
        "users": ("user_id", "username", "password_hash", "credential_version", "status", "created_at", "updated_at",
                  "password_changed_at", "last_login_at"),
        "memberships": ("user_id", "workspace_id", "role", "created_at"),
        "sessions": ("session_key", "user_id", "credential_version", "selected_workspace_id", "created_at",
                     "last_seen_at", "idle_expires_at", "absolute_expires_at", "revoked_at", "revoke_reason"),
        "login_throttle": ("bucket", "kind", "attempts", "window_start", "blocked_until", "updated_at"),
        "workspace_activity": ("workspace_id", "last_activity_at"),  # 5.5
        "agent_jobs": ("job_id", "workspace_id", "initiated_by", "idempotency_key", "request_digest", "kind", "payload",
                       "state", "attempts", "max_attempts", "fencing_token", "lease_owner", "lease_expires_at",
                       "cancel_requested", "effects_started", "quota_period", "quota_reserved", "quota_used",
                       "result_run_id", "error", "created_at", "updated_at", "finished_at"),  # 5.8 (version 3)
        "quota_budgets": ("scope", "period", "limit_units", "reserved_units", "used_units", "updated_at"),  # 5.8
    }
    assert cp.CONTROL_SCHEMA_VERSION == "3"


def test_postgresql_ddl_carries_the_regex_checks_and_foreign_keys():
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateTable
    ddl = {t.name: str(CreateTable(t).compile(dialect=postgresql.dialect())) for t in cp.control_metadata.tables.values()}
    assert "udyog_control.users" in ddl["users"] and "^usr_[0-9a-f]{32}$" in ddl["users"]
    assert "^[a-z0-9._-]{3,32}$" in ddl["users"] and "^ws_[0-9a-f]{16}$" in ddl["workspaces"]
    assert "REFERENCES udyog_control.users (user_id) ON DELETE RESTRICT" in ddl["memberships"]
    assert "REFERENCES udyog_control.workspaces (workspace_id) ON DELETE RESTRICT" in ddl["sessions"]
    assert "idle_expires_at <= absolute_expires_at" in ddl["sessions"]
    for name in cp.CONTROL_TABLES:  # every table is schema-qualified in its DDL
        assert f"CREATE TABLE udyog_control.{name}" in ddl[name]


# ================================================================ migrations
def test_migration_plan_creates_only_from_nothing_and_accepts_only_the_current_version():
    every = set(cp.CONTROL_TABLES)
    assert cp.plan_control_migration(False, set(), None).action == "create"
    assert cp.plan_control_migration(True, every, cp.CONTROL_SCHEMA_VERSION).action == "current"
    for exists, tables, version in ((True, set(), None),                     # unexpected empty schema: not adopted
                                    (True, every - {"sessions"}, "3"),        # partial
                                    (True, every - {"workspace_activity"}, "3"),  # a 5.4-shaped table set
                                    (True, every | {"extra"}, "3"),           # unexpected table
                                    (True, every, "2"),                       # v2 label on v3 tables: damaged
                                    (True, set(cp.CONTROL_V2_TABLES) - {"sessions"}, "2"),  # partial v2
                                    (True, every, None),                      # no version record
                                    (True, every, "1"),                       # the unreleased 5.4 version: refused
                                    (True, every, "4"),                       # newer
                                    (True, every, "0"), (True, every, "2.0")):  # unknown
        with pytest.raises(cp.ControlSchemaMismatch):
            cp.plan_control_migration(exists, tables, version)


def test_a_released_version_2_schema_is_upgraded_by_adding_only_the_5_8_tables(db):
    """5.8: exactly the v2 table set at version "2" -> "upgrade": agent_jobs and quota_budgets are added, the version
    becomes "3", and every existing row is untouched. Anything else at "2" is refused (see the plan test)."""
    assert cp.plan_control_migration(True, set(cp.CONTROL_V2_TABLES), "2").action == "upgrade"
    with db.admin.connect() as c, c.begin():
        c.exec_driver_sql("DROP TABLE udyog_control.quota_budgets")
        c.exec_driver_sql("DROP TABLE udyog_control.agent_jobs")
        c.execute(update(cp.control_meta).values(value="2"))
        before = c.execute(select(cp.control_meta)).all()
    with pytest.raises(cp.ControlSchemaMismatch):
        cp.verify_control_schema(db.control)  # never served before the operator upgrade
    with cp._transaction(db.admin) as c:
        assert cp._migrate_in(c, db.clock()) == "upgraded"
    with cp._transaction(db.admin) as c:
        assert cp._migrate_in(c, db.clock()) == "current"
    cp.verify_control_schema(db.control)
    with db.admin.connect() as c:
        assert c.execute(select(cp.control_meta.c.value)).scalar() == "3" and len(before) == 1


def test_migration_creates_then_reports_current_and_never_recreates(tmp_path):
    control, admin = control_engines(tmp_path, migrate=False)
    try:
        with cp._transaction(admin) as c:
            assert cp._migrate_in(c, Clock()()) == "created"
        with cp._transaction(admin) as c:
            assert cp._migrate_in(c, Clock()()) == "current"
        cp.verify_control_schema(control)
    finally:
        control.dispose()
        admin.dispose()


@pytest.mark.parametrize("damage", ["drop_table", "newer_version", "no_version", "extra_column"])
def test_migration_refuses_damaged_or_unknown_schemas_without_repairing(db, damage):
    with db.admin.connect() as c, c.begin():
        if damage == "drop_table":
            c.exec_driver_sql("DROP TABLE udyog_control.login_throttle")
        elif damage == "newer_version":
            c.execute(update(cp.control_meta).values(value="4"))
        elif damage == "no_version":
            c.execute(cp.control_meta.delete())
        else:
            c.exec_driver_sql("ALTER TABLE udyog_control.users ADD COLUMN surprise TEXT")
    with pytest.raises(cp.ControlSchemaMismatch):
        with cp._transaction(db.admin) as c:
            cp._migrate_in(c, db.clock())
    with db.admin.connect() as c:  # nothing was repaired
        tables = {r[0] for r in c.exec_driver_sql("SELECT name FROM udyog_control.sqlite_master WHERE type='table'")}
        version = c.execute(select(cp.control_meta.c.value)).scalar()
        users_cols = {r[1] for r in c.exec_driver_sql("PRAGMA udyog_control.table_info(users)")}
    assert ("login_throttle" in tables) is (damage != "drop_table")
    assert version == {"newer_version": "4", "no_version": None}.get(damage, cp.CONTROL_SCHEMA_VERSION)
    assert ("surprise" in users_cols) is (damage == "extra_column")
    # 5.4f: the read-only startup check makes the SAME decision as the migration for every kind of damage (a dropped
    # table or an extra column used to pass because only the version record was compared), and repairs nothing.
    with pytest.raises(cp.ControlSchemaMismatch, match="refused"):
        cp.verify_control_schema(db.control)


def test_migrations_and_grants_refuse_anything_but_a_postgresql_admin_engine(db):
    with pytest.raises(WrongEngineRole):
        cp.apply_control_migrations(db.control)
    with pytest.raises(cp.ControlPlaneMisuse):
        cp.apply_control_migrations(db.admin)  # SQLite: never the production migration path
    with pytest.raises(WrongEngineRole):
        cp.grant_control_runtime(db.control, "udyog_control_rt")
    with pytest.raises(cp.ControlPlaneMisuse):
        cp.grant_control_runtime(db.admin, "udyog_control_rt")


def test_verify_control_schema_is_read_only_and_refuses_a_missing_schema(tmp_path):
    control, admin = control_engines(tmp_path, migrate=False)
    try:
        with pytest.raises(cp.ControlSchemaMismatch):
            cp.verify_control_schema(control)
        with admin.connect() as c:
            assert c.exec_driver_sql("SELECT count(*) FROM udyog_control.sqlite_master").scalar() == 0  # no DDL
    finally:
        control.dispose()
        admin.dispose()


# ================================================================ connections and engines
def test_control_plane_connections_refuse_any_schema_translate_map(db):
    translated = db.control.execution_options(schema_translate_map={None: WS_A.name})
    with pytest.raises(cp.ControlPlaneMisuse):
        cp.ControlPlane(translated).user_for_login("asha")
    with pytest.raises(cp.ControlPlaneMisuse):
        cp.ControlPlaneDirectory(cp.ControlPlane(translated)).lookup("wsA")


def test_engine_roles_are_checked_for_every_component(db, tmp_path):
    with pytest.raises(WrongEngineRole):
        cp.ControlPlane(db.admin)
    with pytest.raises(WrongEngineRole):
        cp.ControlAdmin(db.control)
    runtime = sqlite_engine(tmp_path, RUNTIME_ENGINE)
    try:
        with pytest.raises(WrongEngineRole):
            cp.ControlPlane(runtime)
        with pytest.raises(WrongEngineRole):
            cp.verify_control_schema(runtime)
    finally:
        runtime.dispose()
    with pytest.raises(TypeError):
        cp.ControlPlaneDirectory(object())


def test_the_control_engine_factory_uses_the_safe_postgresql_settings():
    e = cp.make_control_engine("postgresql://ctl:placeholder-not-a-secret@127.0.0.1:1/nowhere")
    try:
        assert cp.engine_role(e) == cp.CONTROL_ENGINE and e.dialect.name == "postgresql"
        assert e.hide_parameters is True and e.pool.size() == 5  # created without connecting
    finally:
        e.dispose()
    from api.workspace_storage import StorageConfigError
    with pytest.raises(StorageConfigError, match="PostgreSQL only"):
        cp.make_control_engine("sqlite:///never-created.db")


class _Disposable:
    def __init__(self, role, log, fail=False):
        from api.store_sql import ENGINE_ROLE_OPTION
        self._role, self._log, self._fail = role, log, fail
        self.opts = {ENGINE_ROLE_OPTION: role}

    def get_execution_options(self):
        return self.opts

    def dispose(self):
        self._log.append(self._role)
        if self._fail:
            raise RuntimeError("dispose failed")


def test_hosted_engines_close_every_engine_exactly_once_even_if_one_fails():
    from api.workspace_storage import SharedEngines, StorageConfigError
    log = []
    shared = SharedEngines(_Disposable(RUNTIME_ENGINE, log), _Disposable(ADMIN_ENGINE, log))
    he = cp.HostedEngines(shared, _Disposable(cp.CONTROL_ENGINE, log, fail=True))
    assert he.runtime is shared.runtime and he.control is not None
    with pytest.raises(StorageConfigError):
        he.close()
    he.close()  # idempotent
    assert log == [cp.CONTROL_ENGINE, RUNTIME_ENGINE, ADMIN_ENGINE] and he.closed and shared.closed
    with pytest.raises(cp.ControlPlaneMisuse):
        he.control
    with pytest.raises(WrongEngineRole):
        cp.HostedEngines(SharedEngines(_Disposable(RUNTIME_ENGINE, []), _Disposable(ADMIN_ENGINE, [])),
                         _Disposable(RUNTIME_ENGINE, []))


# ================================================================ database-enforced integrity
@pytest.mark.parametrize("bad", [
    dict(table="users", values=dict(user_id=U2, username="asha", password_hash="x", credential_version=1,
                                    status="active")),            # duplicate username
    dict(table="users", values=dict(user_id=U2, username="ravi", password_hash="x", credential_version=1,
                                    status="root")),               # unknown status
    dict(table="users", values=dict(user_id=U2, username="ravi", password_hash="x", credential_version=0,
                                    status="active")),             # credential version < 1
    dict(table="users", values=dict(user_id=U2, username="ab", password_hash="x", credential_version=1,
                                    status="active")),             # username too short
    dict(table="memberships", values=dict(user_id=U2, workspace_id="wsA", role="owner")),  # unknown user (FK)
    dict(table="memberships", values=dict(user_id=U1, workspace_id="nope", role="owner")),  # unknown workspace (FK)
    dict(table="memberships", values=dict(user_id=U1, workspace_id="wsA", role="admin")),   # unknown role
    dict(table="workspaces", values=dict(workspace_id="wsB", schema_name=WS_A.name, kind="business", state="active",
                                         owner_phone="")),          # schema registered twice
    dict(table="workspaces", values=dict(workspace_id="wsC", schema_name="ws_cccccccccccccccc", kind="premium",
                                         state="active", owner_phone="")),  # unknown kind
])
def test_constraints_are_enforced_by_the_database(db, bad):
    db.adm.register_workspace("wsA", WS_A, kind="business")
    _user(db)
    now = db.clock()
    stamps = {"users": dict(created_at=now, updated_at=now, password_changed_at=now),
              "memberships": dict(created_at=now), "workspaces": dict(created_at=now, updated_at=now)}
    with pytest.raises(IntegrityError):
        with db.admin.connect() as c, c.begin():
            c.execute(insert(cp.control_metadata.tables[f"udyog_control.{bad['table']}"])
                      .values(**bad["values"], **stamps[bad["table"]]))


def test_session_rows_must_be_internally_consistent(db):
    user = _user(db)
    now = db.clock()
    base = dict(session_key=KEY(1), user_id=user.user_id, credential_version=1, selected_workspace_id=None,
                created_at=now, last_seen_at=now, idle_expires_at=now + timedelta(hours=8),
                absolute_expires_at=now + timedelta(days=7), revoked_at=None, revoke_reason=None)
    for broken in (dict(revoked_at=now),                                    # revoked without a reason
                   dict(revoke_reason="logout"),                            # a reason without revocation
                   dict(revoked_at=now, revoke_reason="because"),           # unknown reason
                   dict(idle_expires_at=now + timedelta(days=8)),           # idle beyond absolute
                   dict(session_key="short")):                              # not a digest
        with pytest.raises(IntegrityError):
            with db.admin.connect() as c, c.begin():
                c.execute(insert(cp.sessions).values(**(base | broken)))


# ================================================================ directory
def test_directory_lookup_builds_the_trusted_record(db):
    db.adm.register_workspace("wsA", WS_A, kind="business", unit_name="Alpha Fab", owner_phone="910000001111")
    rec = cp.ControlPlaneDirectory(db.cp).lookup("wsA")
    assert rec == wc.WorkspaceRecord("wsA", WS_A, wc.WorkspaceConfig("910000001111", "Alpha Fab"), wc.ACTIVE,
                                     schema_version=cp.WORKSPACE_SCHEMA_VERSION, generation=1,
                                     kind="business")  # 5.5; 5.7: workspace schema version 2
    assert cp.ControlPlaneDirectory(db.cp).lookup("wsZ") is None
    for hostile in ("", "ws A", "x" * 65, "../wsA", None, 7, WS_A.name + ";"):
        assert cp.ControlPlaneDirectory(db.cp).lookup(hostile) is None


def test_a_tampered_directory_row_is_refused_never_served(db):
    db.adm.register_workspace("wsA", WS_A, kind="business")
    with db.admin.connect() as c, c.begin():  # SQLite has no regex CHECK: simulate a corrupted row
        c.execute(update(cp.workspaces).values(schema_name="ws_AAAAAAAAAAAAAAAA"))
    with pytest.raises(cp.ControlIntegrityError):
        cp.ControlPlaneDirectory(db.cp).lookup("wsA")


def test_inactive_directory_records_are_returned_as_such_and_refused_by_the_runtime(db):
    db.adm.register_workspace("wsA", WS_A, kind="trial")
    with db.admin.connect() as c, c.begin():
        c.execute(update(cp.workspaces).values(state="suspended"))
    rec = cp.ControlPlaneDirectory(db.cp).lookup("wsA")
    assert rec.state == "suspended"


def test_register_workspace_refuses_duplicates_and_invalid_input(db):
    db.adm.register_workspace("wsA", WS_A, kind="business")
    for args, kw in ((("wsA", WS_B), {"kind": "business"}), (("wsB", WS_A), {"kind": "business"}),
                     (("ws A", WS_B), {"kind": "business"}), (("wsB", WS_B.name), {"kind": "business"}),
                     (("wsB", WS_B), {"kind": "enterprise"})):
        with pytest.raises(cp.AdminRefused):
            db.adm.register_workspace(*args, **kw)


# ================================================================ admin operations
def test_status_and_password_changes_bump_the_version_and_revoke_every_session(db):
    user = _user(db)
    for n in (1, 2, 3):
        assert _issue(db, user, KEY(n)) is not None
    assert db.adm.set_status("asha", "suspended") == 3
    after = db.cp.user_for_login("asha")
    assert after.status == "suspended" and after.credential_version == user.credential_version + 1
    assert all(_state(db, KEY(n)).revoked for n in (1, 2, 3))
    db.adm.set_status("asha", "active")
    fresh = db.cp.user_for_login("asha")
    assert _issue(db, fresh, KEY(4)) is not None
    assert db.adm.set_password("asha", FAKE_HASH.replace("B", "C")) == 1
    assert _state(db, KEY(4)).revoked and not _state(db, KEY(1)).valid_at(db.clock())
    with pytest.raises(cp.AdminRefused):
        db.adm.set_status("nobody", "active")
    with pytest.raises(cp.AdminRefused):
        db.adm.set_status("asha", "root")


def test_memberships_add_and_remove(db):
    db.adm.register_workspace("wsA", WS_A, kind="business")
    _user(db)
    db.adm.add_membership("asha", "wsA", "member")
    with pytest.raises(cp.AdminRefused):
        db.adm.add_membership("asha", "wsA", "owner")  # already a member
    with pytest.raises(cp.AdminRefused):
        db.adm.add_membership("asha", "wsZ", "owner")
    with pytest.raises(cp.AdminRefused):
        db.adm.add_membership("asha", "wsA", "superadmin")
    assert [m.role for m in db.cp.memberships_for(U1)] == ["member"]
    db.adm.remove_membership("asha", "wsA")
    assert db.cp.memberships_for(U1) == []
    with pytest.raises(cp.AdminRefused):
        db.adm.remove_membership("asha", "wsA")


def test_prune_deletes_only_long_ended_sessions_and_idle_throttle_rows(db):
    user = _user(db)
    _issue(db, user, KEY(1))
    db.cp.reserve_attempt([("user", "c" * 64)], db.clock(), cp.ThrottlePolicy())
    db.clock.advance(days=40)
    _issue(db, db.cp.user_for_login("asha"), KEY(2))
    assert db.adm.prune() == (1, 1)
    assert _state(db, KEY(1)) is None and _state(db, KEY(2)) is not None


# ================================================================ throttle
def test_attempts_are_reserved_up_to_the_limit_then_the_bucket_is_blocked_temporarily(db):
    pol = cp.ThrottlePolicy(user_limit=3, addr_limit=100, window=timedelta(minutes=15), block=timedelta(minutes=15))
    b = [("user", "d" * 64)]
    assert [bool(db.cp.reserve_attempt(b, db.clock(), pol)) for _ in range(4)] == [True, True, True, False]
    db.clock.advance(minutes=14)
    assert not db.cp.reserve_attempt(b, db.clock(), pol)  # still blocked
    db.clock.advance(minutes=2)
    r = db.cp.reserve_attempt(b, db.clock(), pol)         # block over: a new window
    assert r and r.at == db.clock() and r.buckets == (("user", "d" * 64, db.clock()),)  # its exact (new) window


def test_a_refused_reservation_says_when_the_bucket_reopens_and_an_operator_can_clear_it(db):
    pol = cp.ThrottlePolicy(user_limit=1, window=timedelta(minutes=15), block=timedelta(minutes=15))
    b = [("user", "e" * 64)]
    assert db.cp.reserve_attempt(b, db.clock(), pol)
    refused = db.cp.reserve_attempt(b, db.clock(), pol)
    assert not refused and refused.retry_at == db.clock() + timedelta(minutes=15)
    assert cp.retry_after_seconds(refused.retry_at, db.clock()) == 15 * 60
    assert cp.retry_after_seconds(None, db.clock()) is None
    assert db.adm.clear_throttle(["e" * 64]) == 1  # the operator's temporary-cooldown remedy
    assert db.cp.reserve_attempt(b, db.clock(), pol)  # the bucket is open again: an ordinary attempt, not a bypass
    assert db.adm.clear_throttle([]) == 0


def test_a_released_busy_reservation_leaves_no_attempt_behind(db):
    pol = cp.ThrottlePolicy(user_limit=10)
    b = [("user", "f" * 64)]
    reservation = db.cp.reserve_attempt(b, db.clock(), pol)
    assert reservation and _attempts(db, "f" * 64) == 1
    db.cp.release_attempt(reservation, db.clock())
    assert _attempts(db, "f" * 64) == 0
    db.cp.release_attempt(reservation, db.clock())  # idempotent: nothing goes below zero
    assert _attempts(db, "f" * 64) == 0


def _attempts(db, bucket):
    with db.admin.connect() as c:
        return c.execute(select(cp.login_throttle.c.attempts).where(cp.login_throttle.c.bucket == bucket)).scalar()


def test_a_successful_issue_releases_only_its_own_reservation(db):
    """Regression (5.4f review): a success used to reset the username bucket to zero, erasing attempts that parallel
    requests had reserved, so a guesser racing the real user regained a full budget at every real login."""
    user, ub = _user(db), "b" * 64
    pol = cp.ThrottlePolicy(user_limit=10)
    mine = db.cp.reserve_attempt([("user", ub)], db.clock(), pol)
    for _ in range(6):  # concurrent guesses reserved while this login was verifying
        assert db.cp.reserve_attempt([("user", ub)], db.clock(), pol)
    assert _attempts(db, ub) == 7
    assert _issue(db, user, KEY(1), reservation=mine) is not None
    assert _attempts(db, ub) == 6  # exactly its own attempt given back; the six parallel guesses still count


def test_a_reservation_from_an_earlier_window_releases_nothing(db):
    user, ub = _user(db), "b" * 64
    pol = cp.ThrottlePolicy(user_limit=10, window=timedelta(minutes=15))
    mine = db.cp.reserve_attempt([("user", ub)], db.clock(), pol)
    db.clock.advance(minutes=16)
    assert db.cp.reserve_attempt([("user", ub)], db.clock(), pol)  # a new window, started after `mine`
    assert _issue(db, db.cp.user_for_login("asha") or user, KEY(1), reservation=mine) is not None
    assert _attempts(db, ub) == 1  # the new window's attempt is not given back by an old reservation


def test_decision_times_are_read_after_the_rows_are_read_or_locked(db):
    """Regression (5.4f review): a time captured before waiting for a connection or lock could authorise a session
    that had expired meanwhile. Every repository method takes a clock and reads it after its read / lock."""
    user = _user(db)
    _issue(db, user, KEY(1))
    reads = []

    def late_clock():  # simulates a long wait between the request start and the database read
        reads.append(1)
        return db.clock() + timedelta(hours=9)
    s = db.cp.session_state(KEY(1), late_clock, activity_interval=timedelta(minutes=5), idle=timedelta(hours=8))
    assert reads and s.checked_at == db.clock() + timedelta(hours=9) and not s.valid()
    assert not db.cp.select_workspace(KEY(1), U1, "wsA", late_clock)
    with pytest.raises(cp.ControlPlaneMisuse):
        db.cp.revoke_session(KEY(1), lambda: datetime(2026, 12, 4, 10, 0))  # naive: refused, nothing written


def test_activity_updates_never_move_timestamps_backwards(db):
    user = _user(db)
    _issue(db, user, KEY(1))
    t0 = db.clock()
    later, earlier = t0 + timedelta(hours=2), t0 + timedelta(hours=1)
    kw = dict(activity_interval=timedelta(minutes=5), idle=timedelta(hours=8))
    db.cp.session_state(KEY(1), later, **kw)    # the later request commits first
    db.cp.session_state(KEY(1), earlier, **kw)  # a slower request with an earlier time must not undo it
    s = _state(db, KEY(1), now=later)
    assert s.last_seen_at == later and s.idle_expires_at == later + timedelta(hours=8)


class SequenceClock:
    """Returns the given times in order, then the last one forever: models the time moving on between the reads a
    repository method makes (e.g. while it waits for a row lock)."""

    def __init__(self, *times):
        self.times, self.reads = list(times), 0

    def __call__(self):
        self.reads += 1
        return self.times.pop(0) if len(self.times) > 1 else self.times[0]


def test_activity_is_decided_again_at_a_time_read_after_the_session_row_is_locked(db):
    """Regression (5.4 closure): the activity UPDATE used a time read BEFORE it waited for the session row lock, so a
    session that expired during that wait got its idle deadline extended from the stale time (resurrected). The slide
    is now decided on the LOCKED row at a time read after the lock: an expiry during the wait refuses the request and
    writes nothing; a session still valid slides from the post-lock time."""
    user = _user(db)
    _issue(db, user, KEY(1))
    t0, kw = db.clock(), dict(activity_interval=timedelta(minutes=5), idle=timedelta(hours=8))
    before, during = t0 + timedelta(hours=7, minutes=59), t0 + timedelta(hours=8, minutes=1)
    s = db.cp.session_state(KEY(1), SequenceClock(before, during), **kw)
    assert s.checked_at == during and not s.valid()  # expired while waiting: refused
    row = _state(db, KEY(1), now=t0)
    assert row.last_seen_at == t0 and row.idle_expires_at == t0 + timedelta(hours=8)  # nothing extended
    _issue(db, db.cp.user_for_login("asha"), KEY(2))
    later = t0 + timedelta(hours=1, minutes=5)
    s = db.cp.session_state(KEY(2), SequenceClock(t0 + timedelta(hours=1), later), **kw)
    assert s.valid() and s.checked_at == later
    row = _state(db, KEY(2), now=t0)
    assert row.last_seen_at == later and row.idle_expires_at == later + timedelta(hours=8)


def test_a_release_never_touches_a_newer_window_of_any_bucket(db):
    """Regression (5.4 closure): a reservation carried ONE time (the latest of its bucket decisions) and a release
    matched `window_start <= at`. The address bucket is decided first; if the request then waited on the username
    bucket, another request (an instance whose clock is slightly behind, or the same microsecond) could open a NEW
    address window with a start <= that time, and this login's release would forgive an attempt of the new window.
    Each counted bucket now carries the exact window it counted in."""
    user, ub, ab = _user(db), "b" * 64, "a" * 64
    pol = cp.ThrottlePolicy(user_limit=10, addr_limit=10, window=timedelta(minutes=15))
    ws = db.clock()
    assert db.cp.reserve_attempt([("addr", ab)], ws, pol)  # the address window starts at ws
    t_a, t_b = ws + timedelta(minutes=14, seconds=59), ws + timedelta(minutes=15, seconds=5)
    mine = db.cp.reserve_attempt([("addr", ab), ("user", ub)], SequenceClock(t_a, t_a, t_b, t_b), pol)
    assert mine and mine.at == t_b
    lagging = t_b - timedelta(seconds=2)  # >= ws + window: a NEW address window, started before mine.at
    assert db.cp.reserve_attempt([("addr", ab)], lagging, pol)
    assert _attempts(db, ab) == 1
    assert _issue(db, user, KEY(1), reservation=mine, now=t_b + timedelta(seconds=1)) is not None
    assert _attempts(db, ab) == 1  # the new window's attempt still counts
    assert _attempts(db, ub) == 0  # the username bucket's own attempt (same window) was given back


@pytest.mark.parametrize("kind", ["user", "addr"])
def test_a_block_of_either_reserved_bucket_during_verification_refuses_issuance(db, kind):
    """The documented policy: a block that commits while a login is verifying wins, for the username AND the address
    bucket the login counted in. The login is refused (AuthFailed upstream) and its reservation is not released."""
    user, ub, ab = _user(db), "b" * 64, "a" * 64
    pol = cp.ThrottlePolicy(user_limit=3, addr_limit=3)
    mine = db.cp.reserve_attempt([("addr", ab), ("user", ub)], db.clock(), pol)
    other = [("addr", ab)] if kind == "addr" else [("user", ub)]
    while db.cp.reserve_attempt(other, db.clock(), pol):
        pass  # parallel guesses until that bucket is blocked
    assert _issue(db, user, KEY(1), reservation=mine) is None
    assert _state(db, KEY(1)) is None
    assert _attempts(db, ab if kind == "addr" else ub) == 4  # nothing given back to a blocked bucket


def test_a_blocked_address_bucket_stops_before_any_username_row_is_created(db):
    pol = cp.ThrottlePolicy(user_limit=100, addr_limit=1)
    assert db.cp.reserve_attempt([("addr", "a" * 64), ("user", "e" * 64)], db.clock(), pol)
    assert not db.cp.reserve_attempt([("addr", "a" * 64), ("user", "f" * 64)], db.clock(), pol)
    with db.admin.connect() as c:
        buckets = set(c.execute(select(cp.login_throttle.c.bucket)).scalars())
    assert buckets == {"a" * 64, "e" * 64}


def test_concurrent_reservations_never_exceed_the_limit(db):
    pol = cp.ThrottlePolicy(user_limit=5)
    results, start = [], threading.Barrier(20)

    def attempt():
        start.wait()
        results.append(bool(db.cp.reserve_attempt([("user", "9" * 64)], db.clock(), pol)))
    threads = [threading.Thread(target=attempt) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert len(results) == 20 and results.count(True) == 5


# ================================================================ sessions
def test_activity_slides_the_idle_deadline_but_never_past_the_absolute_one(db):
    user = _user(db)
    _issue(db, user, KEY(1))
    t0 = db.clock()
    s = _state(db, KEY(1))
    assert s.valid_at(t0) and s.idle_expires_at == t0 + timedelta(hours=8)
    db.clock.advance(minutes=4)
    assert _state(db, KEY(1)).last_seen_at == t0  # within the activity interval: no write
    for _ in range(25):  # keep it busy for ~7 days
        db.clock.advance(hours=7)
        if not _state(db, KEY(1)).valid_at(db.clock()):
            break
    s = _state(db, KEY(1))
    assert s.absolute_expires_at == t0 + timedelta(days=7) and s.idle_expires_at <= s.absolute_expires_at
    assert not s.valid_at(db.clock()) and db.clock() >= s.absolute_expires_at


def test_activity_never_revives_an_expired_or_revoked_session(db):
    user = _user(db)
    _issue(db, user, KEY(1))
    _issue(db, user, KEY(2))
    t0 = db.clock()
    db.clock.advance(hours=9)  # idle-expired
    s = _state(db, KEY(1))
    assert not s.valid_at(db.clock()) and s.idle_expires_at == t0 + timedelta(hours=8)  # untouched
    assert db.cp.revoke_session(KEY(2), db.clock()) and not db.cp.revoke_session(KEY(2), db.clock())
    s2 = _state(db, KEY(2))
    assert s2.revoked and s2.last_seen_at == t0


def test_issue_session_revalidates_status_version_and_block_atomically(db):
    user = _user(db)
    db.adm.set_status("asha", "suspended")
    assert _issue(db, user, KEY(1)) is None        # suspended since the read
    db.adm.set_status("asha", "active")
    assert _issue(db, user, KEY(2)) is None        # active again, but a different credential version
    fresh = db.cp.user_for_login("asha")
    pol = cp.ThrottlePolicy(user_limit=1)
    db.cp.reserve_attempt([("user", "b" * 64)], db.clock(), pol)
    db.cp.reserve_attempt([("user", "b" * 64)], db.clock(), pol)  # blocks the bucket _issue uses
    assert _issue(db, fresh, KEY(3)) is None
    db.clock.advance(minutes=16)
    assert _issue(db, fresh, KEY(4)) is not None
    assert _state(db, KEY(1)) is None and _state(db, KEY(3)) is None


def test_rehash_is_compare_and_set(db):
    user = _user(db)
    db.adm.set_password("asha", FAKE_HASH.replace("B", "D"))  # changed concurrently: version and hash differ
    assert _issue(db, user, KEY(1), rehash="NEW") is None
    current = db.cp.user_for_login("asha")
    assert current.password_hash == FAKE_HASH.replace("B", "D")
    assert _issue(db, current, KEY(2), rehash=FAKE_HASH.replace("B", "E")) is not None
    assert db.cp.user_for_login("asha").password_hash == FAKE_HASH.replace("B", "E")


def test_replacing_a_browser_session_revokes_only_that_session(db):
    user = _user(db)
    _issue(db, user, KEY(1))
    _issue(db, user, KEY(2))
    _issue(db, user, KEY(3), replace_key=KEY(1))
    assert _state(db, KEY(1)).revoked and not _state(db, KEY(2)).revoked and not _state(db, KEY(3)).revoked


def test_sessions_beyond_the_cap_evict_the_least_recently_used(db):
    user = _user(db)
    for n in range(1, 4):
        _issue(db, user, KEY(n), max_sessions=3)
        db.clock.advance(minutes=1)
    out = _issue(db, user, KEY(4), max_sessions=3)
    assert out.evicted == 1 and _state(db, KEY(1)).revoked
    assert not any(_state(db, KEY(n)).revoked for n in (2, 3, 4))


def test_the_default_selection_is_the_only_active_membership(db):
    db.adm.register_workspace("wsA", WS_A, kind="business")
    db.adm.register_workspace("wsB", WS_B, kind="trial")
    user = _user(db)
    assert _issue(db, user, KEY(1)).selected_workspace_id is None  # no membership
    db.adm.add_membership("asha", "wsA", "owner")
    assert _issue(db, user, KEY(2)).selected_workspace_id == "wsA"
    db.adm.add_membership("asha", "wsB", "member")
    assert _issue(db, user, KEY(3)).selected_workspace_id is None  # several: the user chooses


def test_workspace_selection_requires_an_active_membership_and_a_valid_session(db):
    db.adm.register_workspace("wsA", WS_A, kind="business")
    db.adm.register_workspace("wsB", WS_B, kind="business")
    user = _user(db)
    db.adm.add_membership("asha", "wsA", "owner")
    _issue(db, user, KEY(1))
    assert db.cp.select_workspace(KEY(1), U1, "wsA", db.clock())
    assert not db.cp.select_workspace(KEY(1), U1, "wsB", db.clock())       # not a member
    assert not db.cp.select_workspace(KEY(1), U2, "wsA", db.clock())       # another user's session
    assert not db.cp.select_workspace(KEY(9), U1, "wsA", db.clock())       # unknown session
    assert not db.cp.select_workspace(KEY(1), U1, "../wsA", db.clock())    # malformed id
    with db.admin.connect() as c, c.begin():
        c.execute(update(cp.workspaces).where(cp.workspaces.c.workspace_id == "wsA").values(state="suspended"))
    assert not db.cp.select_workspace(KEY(1), U1, "wsA", db.clock())       # inactive workspace
    db.clock.advance(hours=9)
    with db.admin.connect() as c, c.begin():
        c.execute(update(cp.workspaces).values(state="active"))
    assert not db.cp.select_workspace(KEY(1), U1, "wsA", db.clock())       # expired session


def test_session_state_reports_membership_of_the_selected_workspace_only(db):
    db.adm.register_workspace("wsA", WS_A, kind="business")
    user = _user(db)
    db.adm.add_membership("asha", "wsA", "member")
    _issue(db, user, KEY(1))
    s = _state(db, KEY(1))
    assert (s.selected_workspace_id, s.role, s.workspace_state) == ("wsA", "member", "active")
    db.adm.remove_membership("asha", "wsA")
    s = _state(db, KEY(1))
    assert (s.selected_workspace_id, s.role) == ("wsA", None)  # the selection stays; the membership is gone


def test_repr_never_shows_hashes_or_session_keys(db):
    user = _user(db)
    _issue(db, user, KEY(1))
    assert FAKE_HASH not in repr(user) and KEY(1) not in repr(_state(db, KEY(1)))


# ================================================================ effective-privilege evaluation (pure)
def _facts(**over):
    f = dict(cu="ctl", su="ctl", search_path='""', rolsuper=False, rolbypassrls=False, rolcreaterole=False,
             rolcreatedb=False, rolreplication=False, member_of_privileged=False, powerful=[], db_create=False,
             db_temp=False, public_create=False, owned_schemas=0, owned_relations=0, workspace_usage=0, control_exists=True,
             schema_usage=True, schema_create=False,
             tables={t: set(p) for t, p in cp.CONTROL_GRANTS.items()},
             any_column={t: set(p) | ({"UPDATE"} if t in ("users", "workspaces") else set())
                         for t, p in cp.CONTROL_GRANTS.items()},
             users_update_columns=set(cp.CONTROL_USER_UPDATE_COLUMNS),
             workspaces_update_columns=set(cp.CONTROL_WORKSPACE_UPDATE_COLUMNS))
    f.update(over)
    return f


def test_the_exact_control_role_has_no_problems_and_every_deviation_is_one():
    assert cp.evaluate_control_role(_facts()) == ()
    deviations = [
        dict(rolsuper=True), dict(member_of_privileged=True), dict(powerful=["pg_read_all_data"]),
        dict(db_create=True), dict(db_temp=True), dict(public_create=True), dict(owned_schemas=1),
        dict(owned_relations=2),
        dict(workspace_usage=1), dict(schema_create=True), dict(schema_usage=False), dict(search_path="public"),
        dict(cu="other"), dict(control_exists=False),
        dict(tables=_facts()["tables"] | {"users": {"SELECT", "DELETE"}}),
        dict(tables=_facts()["tables"] | {"sessions": {"SELECT", "INSERT"}}),
        dict(any_column=_facts()["any_column"] | {"memberships": {"SELECT", "INSERT"}}),
        dict(users_update_columns=set(cp.CONTROL_USER_UPDATE_COLUMNS) | {"status"}),
        dict(users_update_columns={"password_hash"}),
        dict(workspaces_update_columns={"owner_phone"}),
    ]
    for d in deviations:
        assert cp.evaluate_control_role(_facts(**d)), d


def test_the_workspace_runtime_role_must_have_nothing_on_the_control_schema():
    nothing = _facts(schema_usage=False, tables={t: set() for t in cp.CONTROL_TABLES},
                     any_column={t: set() for t in cp.CONTROL_TABLES}, users_update_columns=set(),
                     workspaces_update_columns=set())
    assert cp.evaluate_runtime_exclusion(nothing) == ()
    assert cp.evaluate_runtime_exclusion(_facts(control_exists=False)) == ()
    for d in (dict(schema_usage=True), dict(tables=nothing["tables"] | {"users": {"SELECT"}}),
              dict(any_column=nothing["any_column"] | {"sessions": {"SELECT"}}),
              dict(users_update_columns={"password_hash"})):
        assert cp.evaluate_runtime_exclusion({**nothing, **d}), d


def test_privileges_reachable_only_through_set_role_are_problems_too():
    """5.4f review: has_table_privilege(current_user, ...) counts INHERITED privileges only. A NOINHERIT login, or a
    membership granted WITH INHERIT FALSE, can still SET ROLE to a group holding control-table privileges: the
    evaluators also judge the privileges reachable through any membership (reach_* facts)."""
    nothing = _facts(schema_usage=False, tables={t: set() for t in cp.CONTROL_TABLES},
                     any_column={t: set() for t in cp.CONTROL_TABLES}, users_update_columns=set(),
                     workspaces_update_columns=set())
    reach_nothing = dict(reach_schema_usage=False, reach_schema_create=False, reach_workspace_usage=0,
                         reach_tables=nothing["tables"], reach_any_column=nothing["any_column"],
                         reach_users_update_columns=set(), reach_workspaces_update_columns=set())
    assert cp.evaluate_runtime_exclusion({**nothing, **reach_nothing}) == ()
    for d in (dict(reach_schema_usage=True), dict(reach_tables=nothing["tables"] | {"sessions": {"SELECT"}}),
              dict(reach_any_column=nothing["any_column"] | {"users": {"SELECT"}}),
              dict(reach_users_update_columns={"status"})):
        assert cp.evaluate_runtime_exclusion({**nothing, **reach_nothing, **d}), d
    exact = _facts()
    reach_exact = dict(reach_schema_usage=True, reach_schema_create=False, reach_workspace_usage=0,
                       reach_tables=exact["tables"], reach_any_column=exact["any_column"],
                       reach_users_update_columns=set(cp.CONTROL_USER_UPDATE_COLUMNS),
                       reach_workspaces_update_columns=set(cp.CONTROL_WORKSPACE_UPDATE_COLUMNS))
    assert cp.evaluate_control_role({**exact, **reach_exact}) == ()
    for d in (dict(reach_tables=exact["tables"] | {"sessions": {"SELECT", "INSERT", "UPDATE", "DELETE"}}),
              dict(reach_users_update_columns=set(cp.CONTROL_USER_UPDATE_COLUMNS) | {"status"}),
              dict(reach_schema_create=True), dict(reach_workspace_usage=1)):
        assert cp.evaluate_control_role({**exact, **reach_exact, **d}), d


def test_the_control_role_must_have_no_effective_or_reachable_temporary_privilege():
    """Regression (5.4 closure): TEMP on the database was enforced for the control role only by the test harness. A
    temporary relation lives in pg_temp, which PostgreSQL searches even with an empty search_path, so it could shadow
    an unqualified name. Effective TEMP (own, inherited, PUBLIC: PostgreSQL grants PUBLIC TEMP by default) and TEMP
    reachable through SET ROLE are both problems, and a missing fact is a problem, never a pass."""
    exact = _facts(reach_db_temp=False, reach_db_create=False, reach_public_create=False)
    assert cp.evaluate_control_role(exact) == ()
    for d in (dict(db_temp=True), dict(reach_db_temp=True), dict(reach_db_create=True),
              dict(reach_public_create=True)):
        problems = cp.evaluate_control_role({**exact, **d})
        assert problems, d
    assert any("temporary" in p for p in cp.evaluate_control_role({**exact, "db_temp": True}))
    missing = dict(exact)
    del missing["db_temp"]
    with pytest.raises(KeyError):
        cp.evaluate_control_role(missing)
