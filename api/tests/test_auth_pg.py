"""Batch 5.4f: GENUINE PostgreSQL + PgBouncer acceptance for the control plane and authentication. OWNER: Tarang.

OPT-IN against the disposable udyogsaathi-pg-auth / udyogsaathi-pgbouncer-auth environment only. api/tests/auth_pg_env.py
documents the variables, password files, identity and freshness gates and the tracked cleanup;
api/tests/auth_pg_provision.py provisions it and runs this module (`run`, `run --pooled`).

Every control-plane engine logs in AS udyog_auth_control and every workspace runtime engine AS udyog_auth_runtime, each
with its own password over SCRAM, directly (55434) or through PgBouncer in transaction mode (56434). Migrations, operator
writes and every DDL use the direct administrator connection. No SET ROLE substitute in any positive path (the one
SET ROLE below is a negative probe proving why reachable-role privileges are checked).

Groups
  A   targets: identities per engine; PgBouncer really pools per transaction
  M   migrations: concurrent first migration under the advisory lock; refusal of empty / partial / newer / foreign
      schemas (left untouched); database-enforced CHECKs
  P   privileges: exact effective privileges; leaks through PUBLIC, inherited AND SET-able group membership detected;
      genuine permission-denied errors from the server
  T   authentication concurrency per mode: throttle reservations, success never refills a guesser's budget, no
      connection held while hashing, reset / suspension races, rehash compare-and-set, logout vs activity, time
  E   the assembled hosted runtime (build_hosted_runtime + the real app): tenant isolation with identical ids, tab
      conflicts, membership removal, every business mutation refused, a cancelled login keeps the engines open,
      fail-closed construction
  ZZ  final audit
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from contextlib import contextmanager
from datetime import timedelta
from itertools import count

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

import api.auth as auth
import api.control_plane as cp
import api.workspace_context as wc
import api.workspace_storage as wsg
from api.tests import auth_pg_env as ae
from api.tests import legacy_pg_env as lg
from api.tests import rt_env as rt
from api.tests import workspace_poc as poc
from api.tests.control_sqlite import Clock

pytestmark = pytest.mark.skipif(not ae.requested(), reason="opt-in: needs TEST_AUTH_PG_ENABLED=1 and the disposable "
                                                           "5.4 authentication environment (auth_pg_provision.py)")
ORIGIN = "https://app.example.test"
PW = "correct horse battery staple"
WRONG = "a different long passphrase"
_NAMES = count(1)


class Hasher(auth.CredentialHasher):
    """The production hasher, observed: counts verifications; `gate` (if set) runs inside verify, in its thread."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.verifications, self.gate, self._lock = 0, None, threading.Lock()

    def verify(self, stored, pw):
        with self._lock:
            self.verifications += 1
        gate = self.gate
        if gate is not None:
            gate()
        return super().verify(stored, pw)


# ================================================================ environment and guards
@pytest.fixture(autouse=True, scope="module")
def _module_isolation():
    """dotenv.load_dotenv is a no-op for the whole module (api.main is imported by the E tests)."""
    with lg.dotenv_suppressed():
        yield


@pytest.fixture(scope="module")
def env(_module_isolation):
    cfg = ae.load_config()  # UnsafeTarget (an error, not a skip) on anything malformed
    if cfg is None:
        pytest.skip(f"{ae.ENABLE_VAR} is not set")
    with ae.open_environment(cfg) as e:
        e.joins_at_start = len(rt.JOIN_TIMEOUTS)
        yield e
    assert e.report is not None and e.report.status == "clean", f"cleanup report: {e.report}"
    assert e.report.run_id == cfg.run_id


@pytest.fixture(autouse=True)
def _guarded(env):
    before = rt.live_worker_names()
    if before or poc.busy_probes():
        pytest.fail(f"refused to start: registered worker(s) {before} / busy probes {poc.busy_probes()} still active")
    forbidden = ae.forbidden_env_present(__import__("os").environ)
    if forbidden:
        pytest.fail(f"refused to start: forbidden variable(s) present {forbidden}")
    joins = len(rt.JOIN_TIMEOUTS)
    yield
    left, timed_out = rt.live_worker_names(), rt.JOIN_TIMEOUTS[joins:]
    if left or timed_out or poc.busy_probes():
        pytest.fail(f"worker(s) still running {left}; timed-out joins {timed_out}; busy probes {poc.busy_probes()}")


@pytest.fixture(params=["direct", "pooled"])
def mode(request, env):
    if request.param == "pooled" and not env.pooled:
        pytest.skip(f"pooled variant: needs {ae.POOLED_VAR}=1")
    return request.param


def _admin_exec(env, *statements, params=None):
    with env.admin.connect() as c, c.begin():
        for s in statements:
            c.execute(text(s), params or {})


def _sqlstate(exc) -> str:
    return getattr(getattr(exc, "orig", None), "sqlstate", "") or ""


def ensure_migrated(env) -> None:
    """The control schema at the current version, marked as this run's, with the control role granted."""
    outcome = cp.apply_control_migrations(env.admin)
    if outcome == "created":
        env.tracker.control_created()
    assert outcome in ("created", "current")
    assert env.tracker.records[cp.CONTROL_SCHEMA].state == "marked"
    cp.grant_control_runtime(env.admin, ae.CONTROL)


_SEEDED: dict = {}


def seed(env) -> dict:
    """Once per module: two real workspace schemas (provisioned on the admin engine, tracked, granted to the runtime
    role) registered in the directory, and three accounts. Identical seed ids in both workspaces; wsB carries a marker
    product so a cross-tenant read would be visible."""
    ensure_migrated(env)
    if _SEEDED:
        return _SEEDED
    adm, hasher = cp.ControlAdmin(env.admin), auth.CredentialHasher()
    for wid, kind in (("wsA", "business"), ("wsB", "trial")):
        ws = env.tracker.new_workspace()
        wsg.provision_workspace_schema(env.admin, ws, runtime_role=ae.RUNTIME)
        env.tracker.workspace_created(ws)
        adm.register_workspace(wid, ws, kind=kind, unit_name=f"Unit {wid}", owner_phone="91000000" + wid[-1] * 4)
        _SEEDED[wid] = ws
    from datetime import datetime, timezone
    from api import store_sql as sq
    for wid, product in (("wsA", "tenant-A-only"), ("wsB", "tenant-B-only")):  # IDENTICAL ids, different content
        with env.admin.connect() as c, c.begin():
            t = c.execution_options(schema_translate_map={None: _SEEDED[wid].name})
            for n in (1, 2):
                t.execute(sq.enquiries.insert().values(
                    id=f"enq_same_{n}", product=product, qty=10, place="Pune", freight_payer="buyer",
                    created_at=datetime(2026, 12, n, tzinfo=timezone.utc)))
    for name, ms in (("asha", {"wsA": "owner"}), ("ravi", {"wsA": "member", "wsB": "owner"}),
                     ("meera", {"wsB": "member"})):
        adm.create_user(auth.new_user_id(), name, hasher.hash(auth.check_new_password(PW, name)))
        for w, role in ms.items():
            adm.add_membership(name, w, role)
    return _SEEDED


def _auth(env, mode, *, hasher=None, clock=cp.utc_now, user_limit=5, addr_limit=500):
    return auth.SessionAuth(cp.ControlPlane(env.engine("control", mode)), origins=auth.OriginPolicy([ORIGIN]),
                            hasher=hasher or Hasher(), clock=clock,
                            throttle=cp.ThrottlePolicy(user_limit=user_limit, addr_limit=addr_limit))


def _wait_until_blocked_on_a_row_lock(env, role, timeout=30.0):
    """Deterministic contention: return once a backend of `role` is waiting for a heavyweight (row) lock."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with env.admin.connect() as c:
            if c.execute(text("SELECT count(*) FROM pg_stat_activity WHERE usename = :u AND wait_event_type = 'Lock'"),
                         {"u": role}).scalar():
                return
        time.sleep(0.05)
    pytest.fail("the request never waited for the row lock")


@contextmanager
def _row_locked(env, sql, params):
    """Hold a row lock (SELECT ... FOR UPDATE) in an administrator transaction for the duration of the block."""
    with env.admin.connect() as c:
        tx = c.begin()
        try:
            assert c.execute(text(sql), params).first() is not None
            yield
        finally:
            tx.commit()


def _in_worker(fn, name):
    out = {}
    t = poc.start_worker(lambda: out.setdefault("r", _attempt(fn)), name=f"{name}-{next(_NAMES)}")
    return t, out


def _finish(t):
    t.join(60)
    assert not t.is_alive(), "the worker did not finish after the lock was released"


def _clear_throttle(env):
    _admin_exec(env, "DELETE FROM udyog_control.login_throttle")


def _req(token, method="GET", **headers):
    hdrs = [(b"cookie", f"{auth.SESSION_COOKIE}={token}".encode())]
    hdrs += [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]
    return wc.HostedRequest(method, "/x", tuple(hdrs))


def _attempt(fn):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - the type is the outcome
        return type(e).__name__


@contextmanager
def _gated_login(sa, username, password=PW, client="198.51.100.1"):
    """Start a login in a REGISTERED worker and hold it inside password verification until released."""
    entered, release, out = threading.Event(), threading.Event(), {}

    def gate():
        sa.hasher.gate = None
        entered.set()
        release.wait(60)
    sa.hasher.gate = gate
    t = poc.start_worker(lambda: out.setdefault("r", _attempt(lambda: sa.login(username, password, client=client))),
                         name=f"auth-gated-login-{next(_NAMES)}")
    assert entered.wait(60), "the login never reached verification"
    try:
        yield out
    finally:
        release.set()
        t.join(120)
        assert not t.is_alive(), "the gated login did not finish"


# ================================================================ A: targets
def test_a1_every_engine_is_the_verified_instance_and_its_own_login_role(env):
    expected = {"admin": ae.ADMIN, "control_direct": ae.CONTROL, "runtime_direct": ae.RUNTIME, "owner": ae.OWNER}
    if env.pooled:
        expected |= {"control_pooled": ae.CONTROL, "runtime_pooled": ae.RUNTIME}
    assert {k: v.session_user for k, v in env.identities.items()} == expected
    assert all(v.marker == ae.expected_marker(env.cfg.instance) and v.server_port == ae.SERVER_PORT
               for v in env.identities.values())
    assert len({v.started for v in env.identities.values()}) == 1  # one server behind every target
    for name, engine in env.engines.items():
        with engine.connect() as c:
            assert c.execute(text("SELECT current_setting('search_path')")).scalar() in ("", '""'), name


def test_a2_pgbouncer_pools_per_transaction(env):
    if not env.pooled:
        pytest.skip(f"pooled only: needs {ae.POOLED_VAR}=1")
    first = ae.raw_connect(env.cfg, "runtime-pooled", "udyog_auth_single")  # pool_size = 1
    try:
        pid1 = first.execute("SELECT pg_backend_pid()").fetchone()[0]
        out = {}
        t = poc.start_worker(lambda: out.setdefault("pid", _second_client_pid(env)), name="auth-a2-second-client")
        t.join(20)
        assert not t.is_alive(), "a second client waited behind an idle first client: not transaction pooling"
        assert out["pid"] == pid1  # the ONE server connection served both clients between their transactions
    finally:
        first.close()


def _second_client_pid(env):
    c = ae.raw_connect(env.cfg, "runtime-pooled", "udyog_auth_single")
    try:
        return c.execute("SELECT pg_backend_pid()").fetchone()[0]
    finally:
        c.close()


# ================================================================ M: migrations
def test_m1_concurrent_first_migrations_serialise_under_the_advisory_lock(env):
    with env.admin.connect() as c:
        assert c.execute(text("SELECT to_regnamespace('udyog_control') IS NULL")).scalar()  # fresh: nothing to adopt
    results = poc.bounded_race(6, lambda i: _attempt(lambda: cp.apply_control_migrations(env.admin)), timeout=120)
    assert sorted(results) == ["created"] + ["current"] * 5
    env.tracker.control_created()
    assert cp.apply_control_migrations(env.admin) == "current"
    cp.grant_control_runtime(env.admin, ae.CONTROL)
    for mode in env.modes():
        cp.verify_control_schema(env.engine("control", mode))
    with env.admin.connect() as c:
        assert c.execute(text("SELECT value FROM udyog_control.control_meta")).scalars().all() == \
            [cp.CONTROL_SCHEMA_VERSION]


@pytest.mark.parametrize("damage", ["empty_schema", "partial", "newer", "foreign_table"])
def test_m2_unexpected_schemas_are_refused_never_repaired_and_left_untouched(env, damage):
    ensure_migrated(env)
    if damage == "empty_schema":
        assert env.tracker.drop(cp.CONTROL_SCHEMA)
        _admin_exec(env, "CREATE SCHEMA udyog_control")
        env.tracker.control_created()
    elif damage == "partial":
        _admin_exec(env, "DROP TABLE udyog_control.login_throttle")
    elif damage == "newer":
        _admin_exec(env, "UPDATE udyog_control.control_meta SET value = '99'")
    else:
        _admin_exec(env, "CREATE TABLE udyog_control.extra (x int)")

    def snapshot():
        with env.admin.connect() as c:
            return (sorted(c.execute(text("SELECT relname::text FROM pg_class WHERE relnamespace = "
                                          "'udyog_control'::regnamespace AND relkind = 'r'")).scalars()),
                    c.execute(text("SELECT to_regclass('udyog_control.control_meta') IS NOT NULL")).scalar())
    before = snapshot()
    with pytest.raises(cp.ControlSchemaMismatch):
        cp.apply_control_migrations(env.admin)
    assert snapshot() == before  # nothing repaired, adopted or dropped
    for mode in env.modes():
        with pytest.raises((cp.ControlSchemaMismatch, cp.ControlPlaneError)):
            cp.verify_control_schema(env.engine("control", mode))
    if damage == "foreign_table":
        assert not env.tracker.drop(cp.CONTROL_SCHEMA)  # the tracker refuses: an object it does not expect
        assert "unexpected objects" in env.tracker.records[cp.CONTROL_SCHEMA].reason
        _admin_exec(env, "DROP TABLE udyog_control.extra")  # this test's own table
        env.tracker.control_created()  # re-verified: owner and marker are still this run's
    assert env.tracker.drop(cp.CONTROL_SCHEMA)
    ensure_migrated(env)


def test_m3_postgresql_enforces_the_constraints(env):
    ensure_migrated(env)
    uid = "usr_" + "1" * 32
    cases = [
        ("users", f"INSERT INTO udyog_control.users VALUES ('{uid}', 'Bad Name', 'x', 1, 'active', now(), now(), "
                  "now(), NULL)", "23514"),
        ("users", f"INSERT INTO udyog_control.users VALUES ('usr_X', 'okname', 'x', 1, 'active', now(), now(), now(), "
                  "NULL)", "23514"),
        ("workspaces", "INSERT INTO udyog_control.workspaces VALUES ('wsX', 'ws_ZZZZZZZZZZZZZZZZ', 'business', "
                       "'active', NULL, '', now(), now(), 1, 1, 'pending', NULL, NULL, NULL, NULL)", "23514"),
        ("sessions", "INSERT INTO udyog_control.sessions VALUES ('" + "a" * 64 + f"', '{uid}', 1, NULL, now(), now(), "
                     "now() + interval '1h', now() + interval '1d', NULL, NULL)", "23503"),
    ]
    for _table, sql, state in cases:
        with pytest.raises(DBAPIError) as e:
            _admin_exec(env, sql)
        assert _sqlstate(e.value) == state, sql[:60]
    _admin_exec(env, f"INSERT INTO udyog_control.users VALUES ('{uid}', 'checkuser', 'x', 1, 'active', now(), now(), "
                     "now(), NULL)")
    try:
        for sql in ("INSERT INTO udyog_control.sessions VALUES ('" + "G" * 64 + f"', '{uid}', 1, NULL, now(), now(), "
                    "now() + interval '1h', now() + interval '1d', NULL, NULL)",
                    "INSERT INTO udyog_control.sessions VALUES ('" + "b" * 64 + f"', '{uid}', 1, NULL, now(), now(), "
                    "now() + interval '2d', now() + interval '1d', NULL, NULL)",
                    "INSERT INTO udyog_control.sessions VALUES ('" + "c" * 64 + f"', '{uid}', 1, NULL, now(), now(), "
                    "now() + interval '1h', now() + interval '1d', now(), NULL)"):
            with pytest.raises(DBAPIError) as e:
                _admin_exec(env, sql)
            assert _sqlstate(e.value) == "23514"
    finally:
        _admin_exec(env, f"DELETE FROM udyog_control.users WHERE user_id = '{uid}'")


# ================================================================ P: privileges
def test_p1_the_roles_have_exactly_the_required_effective_privileges(env):
    ensure_migrated(env)
    for mode in env.modes():
        assert cp.check_control_role(env.engine("control", mode)) == ()
        assert cp.check_runtime_exclusion(env.engine("runtime", mode)) == ()
        cp.verify_control_privileges(env.engine("control", mode), env.engine("runtime", mode))


LEAKS = {
    "public_select_users": (
        ["GRANT USAGE ON SCHEMA udyog_control TO PUBLIC", "GRANT SELECT ON udyog_control.users TO PUBLIC"],
        ["REVOKE SELECT ON udyog_control.users FROM PUBLIC", "REVOKE USAGE ON SCHEMA udyog_control FROM PUBLIC"]),
    "public_delete_sessions": (
        ["GRANT DELETE ON udyog_control.sessions TO PUBLIC"], ["REVOKE DELETE ON udyog_control.sessions FROM PUBLIC"]),
    "group_inherited": (
        [f"GRANT USAGE ON SCHEMA udyog_control TO {ae.LEAKY}", f"GRANT SELECT ON udyog_control.sessions TO {ae.LEAKY}",
         f"GRANT {ae.LEAKY} TO {ae.RUNTIME} WITH INHERIT TRUE"],
        [f"REVOKE {ae.LEAKY} FROM {ae.RUNTIME}", f"REVOKE SELECT ON udyog_control.sessions FROM {ae.LEAKY}",
         f"REVOKE USAGE ON SCHEMA udyog_control FROM {ae.LEAKY}"]),
    "group_set_role_only": (
        [f"GRANT USAGE ON SCHEMA udyog_control TO {ae.LEAKY}", f"GRANT SELECT ON udyog_control.sessions TO {ae.LEAKY}",
         f"GRANT {ae.LEAKY} TO {ae.RUNTIME} WITH INHERIT FALSE, SET TRUE"],
        [f"REVOKE {ae.LEAKY} FROM {ae.RUNTIME}", f"REVOKE SELECT ON udyog_control.sessions FROM {ae.LEAKY}",
         f"REVOKE USAGE ON SCHEMA udyog_control FROM {ae.LEAKY}"]),
    "control_group_delete": (
        [f"GRANT USAGE ON SCHEMA udyog_control TO {ae.LEAKY}", f"GRANT DELETE ON udyog_control.sessions TO {ae.LEAKY}",
         f"GRANT {ae.LEAKY} TO {ae.CONTROL} WITH INHERIT FALSE, SET TRUE"],
        [f"REVOKE {ae.LEAKY} FROM {ae.CONTROL}", f"REVOKE DELETE ON udyog_control.sessions FROM {ae.LEAKY}",
         f"REVOKE USAGE ON SCHEMA udyog_control FROM {ae.LEAKY}"]),
    "control_update_status": (
        [f"GRANT UPDATE (status) ON udyog_control.users TO {ae.CONTROL}"],
        [f"REVOKE UPDATE (status) ON udyog_control.users FROM {ae.CONTROL}"]),
}


@pytest.mark.parametrize("leak", sorted(LEAKS))
def test_p2_privileges_through_public_inheritance_or_set_role_are_detected(env, leak):
    ensure_migrated(env)
    grant, revoke = LEAKS[leak]
    _admin_exec(env, *grant)
    try:
        for mode in env.modes():
            problems = (cp.check_control_role(env.engine("control", mode))
                        + cp.check_runtime_exclusion(env.engine("runtime", mode)))
            assert problems, (leak, mode)
            with pytest.raises(cp.InsufficientPrivileges):
                cp.verify_control_privileges(env.engine("control", mode), env.engine("runtime", mode))
        if leak == "group_set_role_only":  # why it matters: NOINHERIT does not stop SET ROLE (negative probe only)
            c = ae.raw_connect(env.cfg, "runtime-direct")
            try:
                with c.transaction():
                    c.execute(f"SET LOCAL ROLE {ae.LEAKY}")
                    assert c.execute("SELECT count(*) FROM udyog_control.sessions").fetchone()[0] >= 0
            finally:
                c.close()
    finally:
        _admin_exec(env, *revoke)
    for mode in env.modes():
        assert cp.check_control_role(env.engine("control", mode)) == ()
        assert cp.check_runtime_exclusion(env.engine("runtime", mode)) == ()


def test_p3_the_database_itself_refuses_the_restricted_roles(env):
    ensure_migrated(env)
    denied = [("runtime", "SELECT password_hash FROM udyog_control.users"),
              ("runtime", "SELECT session_key FROM udyog_control.sessions"),
              ("runtime", "CREATE TEMP TABLE t (x int)"),
              ("runtime", "CREATE SCHEMA evil"),
              ("control", "DELETE FROM udyog_control.sessions"),
              ("control", "UPDATE udyog_control.users SET status = 'active'"),
              ("control", "UPDATE udyog_control.users SET credential_version = 99"),
              ("control", "INSERT INTO udyog_control.memberships VALUES ('x', 'y', 'owner', now())"),
              ("control", "DELETE FROM udyog_control.login_throttle"),
              ("control", "CREATE TABLE udyog_control.evil (x int)"),
              ("control", "CREATE TEMP TABLE t (x int)"),
              ("control", "CREATE SCHEMA evil")]
    if seed(env):
        q = wsg.quote_identifier(env.admin, _SEEDED["wsA"].name)
        denied.append(("control", f"SELECT * FROM {q}.enquiries"))  # the control role never reads business data
    for mode in env.modes():
        for kind, sql in denied:
            with pytest.raises(DBAPIError) as e:
                with env.engine(kind, mode).connect() as c, c.begin():
                    c.execute(text(sql))
            assert _sqlstate(e.value) == "42501", (mode, kind, sql)


TEMP_LEAKS = {
    "public": ([f"GRANT TEMPORARY ON DATABASE {ae.DATABASE} TO PUBLIC"],
               [f"REVOKE TEMPORARY ON DATABASE {ae.DATABASE} FROM PUBLIC"]),
    "direct": ([f"GRANT TEMPORARY ON DATABASE {ae.DATABASE} TO {ae.CONTROL}"],
               [f"REVOKE TEMPORARY ON DATABASE {ae.DATABASE} FROM {ae.CONTROL}"]),
    "set_role_only": ([f"GRANT TEMPORARY ON DATABASE {ae.DATABASE} TO {ae.LEAKY}",
                       f"GRANT {ae.LEAKY} TO {ae.CONTROL} WITH INHERIT FALSE, SET TRUE"],
                      [f"REVOKE {ae.LEAKY} FROM {ae.CONTROL}",
                       f"REVOKE TEMPORARY ON DATABASE {ae.DATABASE} FROM {ae.LEAKY}"]),
}


def _engine_factory(env, tag, made):
    def engines():
        n = f"{tag}{next(_NAMES)}"
        e = cp.HostedEngines(wsg.SharedEngines(env.new_engine(f"{n}_rt", "runtime-direct"),
                                               env.new_engine(f"{n}_ad", "admin")),
                             env.new_engine(f"{n}_ct", "control-direct"))
        made.append(e)
        return e
    return engines


@pytest.mark.parametrize("leak", sorted(TEMP_LEAKS))
def test_p4_effective_or_reachable_temp_on_the_control_role_is_refused(env, leak):
    """5.4 closure: TEMP on the database through PUBLIC (PostgreSQL's default), a direct grant, or a role reachable
    only by SET ROLE is a control-role problem, and build_hosted_runtime refuses to start (closing its engines)."""
    ensure_migrated(env)
    grant, revoke = TEMP_LEAKS[leak]
    made = []
    _admin_exec(env, *grant)
    try:
        c = ae.raw_connect(env.cfg, "control-direct")
        try:  # the leak is real: the control login can create a temporary relation (rolled back)
            with c.transaction(force_rollback=True):
                if leak == "set_role_only":
                    c.execute(f"SET LOCAL ROLE {ae.LEAKY}")  # negative probe only
                c.execute("CREATE TEMP TABLE probe (x int)")
        finally:
            c.close()
        for mode in env.modes():
            problems = cp.check_control_role(env.engine("control", mode))
            assert any("temporary" in p for p in problems), (leak, mode, problems)
        with pytest.raises(cp.InsufficientPrivileges, match="temporary"):
            auth.build_hosted_runtime(_engine_factory(env, "p4", made), origins=auth.OriginPolicy([ORIGIN]))
        assert made and made[-1].closed
    finally:
        _admin_exec(env, *revoke)
    for mode in env.modes():
        assert cp.check_control_role(env.engine("control", mode)) == ()
    with pytest.raises(DBAPIError) as e:  # restored: the database refuses it again
        with env.engine("control", "direct").connect() as conn, conn.begin():
            conn.execute(text("CREATE TEMP TABLE probe (x int)"))
    assert _sqlstate(e.value) == "42501"


# ================================================================ T: authentication on the real control plane
def test_t1_concurrent_guesses_never_exceed_the_reserved_attempts(env, mode):
    seed(env)
    _clear_throttle(env)
    sa = _auth(env, mode)
    out = poc.bounded_race(16, lambda i: _attempt(lambda: sa.login("asha", WRONG, client=f"203.0.113.{i}")),
                           timeout=180)
    assert sorted(out) == ["AuthFailed"] * 5 + ["AuthThrottled"] * 11
    assert sa.hasher.verifications == 5  # reserved BEFORE hashing
    with env.admin.connect() as c:
        row = c.execute(text("SELECT attempts, blocked_until IS NOT NULL FROM udyog_control.login_throttle "
                             "WHERE kind = 'user'")).one()
    assert tuple(row) == (6, True)  # 5 reserved + the refused 6th, which blocked the bucket
    _clear_throttle(env)


def test_t2_a_real_login_never_refills_a_guessers_budget(env, mode):
    seed(env)
    _clear_throttle(env)
    sa = _auth(env, mode)
    for _ in range(2):
        assert _attempt(lambda: sa.login("asha", WRONG, client="203.0.113.50")) == "AuthFailed"
    with _gated_login(sa, "asha") as result:  # the owner's login is verifying (and counted) ...
        guesses = poc.bounded_race(2, lambda i: _attempt(lambda: sa.login("asha", WRONG, client=f"203.0.113.6{i}")))
    assert guesses == ["AuthFailed", "AuthFailed"] and isinstance(result["r"], auth.IssuedSession)
    assert _attempt(lambda: sa.login("asha", WRONG, client="203.0.113.70")) == "AuthFailed"     # 5th failure
    assert _attempt(lambda: sa.login("asha", WRONG, client="203.0.113.71")) == "AuthThrottled"  # blocked
    _clear_throttle(env)


def test_t3_no_connection_or_transaction_is_held_while_hashing(env, mode):
    seed(env)
    _clear_throttle(env)
    sa = _auth(env, mode)
    engine = env.engine("control", mode)
    with _gated_login(sa, "asha"):
        assert engine.pool.checkedout() == 0
        with env.admin.connect() as c:
            held = c.execute(text("SELECT count(*) FROM pg_stat_activity WHERE usename = :u AND (backend_xid IS NOT "
                                  "NULL OR state LIKE 'idle in transaction%')"), {"u": ae.CONTROL}).scalar()
        assert held == 0
    _clear_throttle(env)


@pytest.mark.parametrize("race", ["reset", "suspend", "suspend_then_reactivate", "block", "address_block"])
def test_t4_a_reset_suspension_or_block_during_verification_issues_no_session(env, mode, race):
    seed(env)
    _clear_throttle(env)
    sa, adm = _auth(env, mode), cp.ControlAdmin(env.admin)
    existing = [sa.login("meera", PW).token for _ in range(2)]
    with env.admin.connect() as c:
        before = c.execute(text("SELECT count(*) FROM udyog_control.sessions")).scalar()
        active = c.execute(text("SELECT count(*) FROM udyog_control.sessions s JOIN udyog_control.users u USING "
                                "(user_id) WHERE u.username = 'meera' AND s.revoked_at IS NULL")).scalar()
    assert active >= 2
    with _gated_login(sa, "meera") as result:
        if race == "reset":
            revoked = adm.set_password("meera", auth.CredentialHasher().hash(auth.check_new_password(PW, "meera")))
        elif race == "suspend":
            revoked = adm.set_status("meera", "suspended")
        elif race == "suspend_then_reactivate":
            revoked = adm.set_status("meera", "suspended")
            adm.set_status("meera", "active")
        elif race == "block":  # the USERNAME bucket is blocked by parallel guesses from other addresses
            other = _auth(env, mode)
            for i in range(6):
                _attempt(lambda: other.login("meera", WRONG, client=f"192.0.2.{i}"))
            revoked = 0
        else:  # the ADDRESS bucket this login counted in is blocked by guesses at other usernames from that address
            other = _auth(env, mode, addr_limit=3)
            outcomes = [_attempt(lambda: other.login("asha", WRONG, client="198.51.100.1")) for _ in range(3)]
            assert outcomes == ["AuthFailed", "AuthFailed", "AuthThrottled"]
            revoked = 0
    assert result["r"] == "AuthFailed"
    with env.admin.connect() as c:
        assert c.execute(text("SELECT count(*) FROM udyog_control.sessions")).scalar() == before  # no stale session
    if race not in ("block", "address_block"):
        assert revoked == active  # every active session of the account, in the same transaction
        for tok in existing:
            assert _attempt(lambda: sa.authenticate(_req(tok))) == "AuthenticationRequired"
    if race == "suspend":
        adm.set_status("meera", "active")
    _clear_throttle(env)


def test_t5_a_rehash_never_overwrites_a_concurrently_changed_password(env, mode):
    seed(env)
    _clear_throttle(env)
    adm = cp.ControlAdmin(env.admin)
    adm.set_password("ravi", auth.CredentialHasher().hash(auth.check_new_password(PW, "ravi")))  # policy minimum
    sa = _auth(env, mode, hasher=Hasher(memory_cost=24_576))  # stronger policy: verification wants a rehash
    replacement = auth.CredentialHasher().hash(auth.check_new_password(PW + " v2", "ravi"))
    with _gated_login(sa, "ravi") as result:
        adm.set_password("ravi", replacement)
    assert result["r"] == "AuthFailed"
    ctl = cp.ControlPlane(env.engine("control", mode))
    assert ctl.user_for_login("ravi").password_hash == replacement  # the operator's change won
    assert isinstance(sa.login("ravi", PW + " v2"), auth.IssuedSession)
    assert ctl.user_for_login("ravi").password_hash.startswith("$argon2id$v=19$m=24576,")  # upgraded on success
    adm.set_password("ravi", auth.CredentialHasher().hash(auth.check_new_password(PW, "ravi")))
    _clear_throttle(env)


def test_t6_concurrent_activity_never_resurrects_a_logged_out_session(env, mode):
    seed(env)
    _clear_throttle(env)
    clock = Clock()
    sa = _auth(env, mode, clock=clock)
    issued = sa.login("asha", PW)
    principal = sa.authenticate(_req(issued.token))
    clock.advance(minutes=6)  # activity is due: every request wants to slide the idle deadline
    errors = []

    def hit(i):
        if i == 0:
            sa.logout(principal)
            return "logout"
        for _ in range(5):
            r = _attempt(lambda: sa.authenticate(_req(issued.token)))
            if not (r == "AuthenticationRequired" or isinstance(r, wc.Principal)):
                errors.append(r)
        return "ok"
    poc.bounded_race(9, hit, timeout=120)
    assert errors == []
    assert _attempt(lambda: sa.authenticate(_req(issued.token))) == "AuthenticationRequired"
    with env.admin.connect() as c:
        row = c.execute(text("SELECT revoked_at IS NOT NULL, revoke_reason FROM udyog_control.sessions "
                             "WHERE session_key = :k"), {"k": auth.session_key(issued.token)}).one()
    assert tuple(row) == (True, "logout")


def test_t7_expiry_is_decided_at_the_database_read_and_timestamps_never_go_back(env, mode):
    seed(env)
    _clear_throttle(env)
    clock = Clock()
    sa = _auth(env, mode, clock=clock)
    issued = sa.login("asha", PW)
    ctl, key = cp.ControlPlane(env.engine("control", mode)), auth.session_key(issued.token)
    kw = dict(activity_interval=auth.ACTIVITY_INTERVAL, idle=auth.IDLE_TIMEOUT)
    t0 = clock()
    later, earlier = t0 + timedelta(hours=2), t0 + timedelta(hours=1)
    ctl.session_state(key, later, **kw)
    ctl.session_state(key, earlier, **kw)  # a slower request with an older time commits second
    with env.admin.connect() as c:
        last_seen, idle = c.execute(text("SELECT last_seen_at, idle_expires_at FROM udyog_control.sessions WHERE "
                                         "session_key = :k"), {"k": key}).one()
    assert cp.aware(last_seen) == later and cp.aware(idle) == later + auth.IDLE_TIMEOUT
    late = ctl.session_state(key, lambda: later + timedelta(hours=9), **kw)  # read after a long wait
    assert late is not None and not late.valid()
    clock.advance(hours=11, minutes=1)
    assert _attempt(lambda: sa.authenticate(_req(issued.token))) == "AuthenticationRequired"  # idle-expired
    with env.admin.connect() as c:  # the expired request did not slide anything
        assert cp.aware(c.execute(text("SELECT idle_expires_at FROM udyog_control.sessions WHERE session_key = :k"),
                                  {"k": key}).scalar()) == later + auth.IDLE_TIMEOUT


@pytest.mark.parametrize("outcome", ["expires_during_wait", "still_valid"])
def test_t8_activity_waiting_on_the_session_row_lock_decides_at_the_post_lock_time(env, mode, outcome):
    """Genuine row-lock contention (5.4 closure): an administrator transaction holds the session row; the request's
    activity step must wait for it; the clock moves on during the wait. A session that expired during the wait must
    be refused and NOT extended; one still valid slides from the post-lock time, never from the stale one."""
    seed(env)
    _clear_throttle(env)
    clock = Clock()
    sa = _auth(env, mode, clock=clock)
    issued = sa.login("asha", PW)
    key, t0 = auth.session_key(issued.token), clock()
    ctl = cp.ControlPlane(env.engine("control", mode))
    kw = dict(activity_interval=auth.ACTIVITY_INTERVAL, idle=auth.IDLE_TIMEOUT)
    expires = outcome == "expires_during_wait"
    clock.advance(hours=7, minutes=59 if expires else 50)  # valid, and activity is due
    with _row_locked(env, "SELECT 1 FROM udyog_control.sessions WHERE session_key = :k FOR UPDATE", {"k": key}):
        t, out = _in_worker(lambda: ctl.session_state(key, clock, **kw), "auth-t8-activity")
        _wait_until_blocked_on_a_row_lock(env, ae.CONTROL)
        after = clock.advance(minutes=2 if expires else 5)  # the time moves on while the request waits
    _finish(t)
    state = out["r"]
    assert isinstance(state, cp.SessionState), state
    with env.admin.connect() as c:
        last_seen, idle = c.execute(text("SELECT last_seen_at, idle_expires_at FROM udyog_control.sessions WHERE "
                                         "session_key = :k"), {"k": key}).one()
    if expires:
        assert (cp.aware(last_seen), cp.aware(idle)) == (t0, t0 + auth.IDLE_TIMEOUT)  # not resurrected
        assert _attempt(lambda: sa.authenticate(_req(issued.token))) == "AuthenticationRequired"
        assert state.checked_at == after and not state.valid()
    else:
        assert (cp.aware(last_seen), cp.aware(idle)) == (after, after + auth.IDLE_TIMEOUT)
        assert state.checked_at == after and state.valid()


def test_t9_a_release_never_forgives_an_attempt_of_a_newer_window(env, mode):
    """Genuine contention between the two buckets of one reservation (5.4 closure): the address bucket is decided
    first; the username bucket's row is locked, so the reservation waits while the address window boundary passes.
    A request from an instance whose clock lags slightly then opens a NEW address window starting before the
    reservation's last decision time. The successful login must give back only attempts of the windows it counted in."""
    seed(env)
    _clear_throttle(env)
    ctl, clock = cp.ControlPlane(env.engine("control", mode)), Clock()
    pol = cp.ThrottlePolicy(user_limit=10, addr_limit=10, window=timedelta(minutes=15))
    ab, ub = auth._bucket("addr", "198.51.100.77"), auth._bucket("user", "asha")
    ws = clock()
    assert ctl.reserve_attempt([("addr", ab)], ws, pol) and ctl.reserve_attempt([("user", ub)], ws, pol)
    clock.advance(minutes=14, seconds=59)
    with _row_locked(env, "SELECT 1 FROM udyog_control.login_throttle WHERE bucket = :b FOR UPDATE", {"b": ub}):
        t, out = _in_worker(lambda: ctl.reserve_attempt([("addr", ab), ("user", ub)], clock, pol), "auth-t9-reserve")
        _wait_until_blocked_on_a_row_lock(env, ae.CONTROL)
        t_b = clock.advance(seconds=6)  # the address window (started at ws) ends during the wait
    _finish(t)
    mine = out["r"]
    assert isinstance(mine, cp.Reservation) and mine and mine.at == t_b
    assert ctl.reserve_attempt([("addr", ab)], t_b - timedelta(seconds=2), pol)  # lagging instance: NEW window

    def attempts(b):
        with env.admin.connect() as c:
            return c.execute(text("SELECT attempts FROM udyog_control.login_throttle WHERE bucket = :b"),
                             {"b": b}).scalar()
    assert attempts(ab) == 1
    user = ctl.user_for_login("asha")
    assert ctl.issue_session(user=user, session_key=auth.session_key(auth.new_session_token()), now=clock,
                             idle=auth.IDLE_TIMEOUT, absolute=auth.ABSOLUTE_TIMEOUT, user_bucket=ub,
                             reservation=mine) is not None
    assert attempts(ab) == 1  # the newer window's attempt still counts
    assert attempts(ub) == 0  # this login's own username attempt (its own window) was given back
    _clear_throttle(env)


# ================================================================ E: the assembled hosted runtime
@contextmanager
def _hosted(env, mode, monkeypatch):
    from api import main
    seed(env)
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    n = next(_NAMES)
    runtime_engine = env.new_engine(f"e{n}_runtime", f"runtime-{mode}", None if mode == "direct" else "udyog_auth")
    admin_engine = env.new_engine(f"e{n}_admin", "admin")
    control_engine = env.new_engine(f"e{n}_control", f"control-{mode}", None if mode == "direct" else "udyog_auth")
    runtime = auth.build_hosted_runtime(
        lambda: cp.HostedEngines(wsg.SharedEngines(runtime_engine, admin_engine), control_engine),
        origins=auth.OriginPolicy([ORIGIN]), hasher=Hasher())
    token = poc.register_busy_probe(f"auth-hosted-{n}", runtime.drain)
    wc.activate_hosted(main.app, runtime)
    try:
        yield runtime, main.app
    finally:
        wc.deactivate_hosted(main.app)
        outcome = poc.release_hosted_runtime(token, runtime, 60)
        assert outcome, f"hosted runtime release: {outcome}"


def _client(app):
    from fastapi.testclient import TestClient
    return TestClient(app, base_url=ORIGIN, raise_server_exceptions=False)


def _call(client, method, path, *, token=None, csrf=None, workspace=None, json_body=None):
    client.cookies.clear()
    h = {"Origin": ORIGIN}
    if token:
        h["Cookie"] = f"{auth.SESSION_COOKIE}={token}"
    if csrf:
        h["X-CSRF-Token"] = csrf
    if workspace:
        h["X-Udyog-Workspace"] = workspace
    return client.request(method, path, headers=h, **({"json": json_body} if json_body is not None else {}))


def _login(client, username):
    r = _call(client, "POST", "/auth/login", json_body={"username": username, "password": PW})
    assert r.status_code == 200, r.status_code
    return r.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1], r.json()


def _ids(env, wid):
    q = wsg.quote_identifier(env.admin, _SEEDED[wid].name)
    with env.admin.connect() as c:
        return sorted(c.execute(text(f"SELECT id FROM {q}.enquiries")).scalars())


def test_e1_tenant_isolation_with_identical_ids_tab_conflicts_and_membership_removal(env, mode, monkeypatch):
    seed(env)
    _clear_throttle(env)
    assert _ids(env, "wsA") == _ids(env, "wsB") and _ids(env, "wsA")  # the same object ids in both tenants
    with _hosted(env, mode, monkeypatch) as (_runtime, app):
        c = _client(app)
        token, body = _login(c, "asha")
        assert body["selected_workspace_id"] == "wsA" and token not in json.dumps(body)
        a = _call(c, "GET", "/enquiries", token=token, workspace="wsA")
        assert a.status_code == 200 and a.headers["cache-control"] == "no-store"
        assert sorted(e["id"] for e in a.json()) == _ids(env, "wsA") and "tenant-B-only" not in a.text
        for header in ("wsB", None, _SEEDED["wsA"].name, "wsA,wsB"):
            r = _call(c, "GET", "/enquiries", token=token, workspace=header)
            assert r.status_code == 409 and "tenant-B-only" not in r.text, header
        rtok, rbody = _login(c, "ravi")  # member of wsA, owner of wsB: two tabs
        csrf = rbody["csrf_token"]
        assert _call(c, "POST", "/auth/workspace", token=rtok, csrf=csrf,
                     json_body={"workspace_id": "wsA"}).status_code == 200
        assert "tenant-B-only" not in _call(c, "GET", "/enquiries", token=rtok, workspace="wsA").text
        assert _call(c, "POST", "/auth/workspace", token=rtok, csrf=csrf,
                     json_body={"workspace_id": "wsB"}).status_code == 200  # tab 2
        stale = _call(c, "GET", "/enquiries", token=rtok, workspace="wsA")  # tab 1
        assert stale.status_code == 409 and "tenant-B-only" not in stale.text
        assert "tenant-B-only" in _call(c, "GET", "/enquiries", token=rtok, workspace="wsB").text
        adm = cp.ControlAdmin(env.admin)
        adm.remove_membership("asha", "wsA")
        try:
            gone = _call(c, "GET", "/enquiries", token=token, workspace="wsA")
            assert gone.status_code == 403 and gone.json() == {"detail": wc.ACCESS_REFUSED}
        finally:
            adm.add_membership("asha", "wsA", "owner")
        assert _call(c, "GET", "/enquiries", token=token, workspace="wsA").status_code == 200


def test_e2_concurrent_tab_switching_never_serves_another_workspace(env, mode, monkeypatch):
    seed(env)
    _clear_throttle(env)
    with _hosted(env, mode, monkeypatch) as (_runtime, app):
        c0 = _client(app)
        token, body = _login(c0, "ravi")
        csrf = body["csrf_token"]

        def tab(i):
            c, wid, served = _client(app), ("wsA", "wsB")[i % 2], []
            for _ in range(6):
                _call(c, "POST", "/auth/workspace", token=token, csrf=csrf, json_body={"workspace_id": wid})
                r = _call(c, "GET", "/enquiries", token=token, workspace=wid)
                if r.status_code == 200:
                    served.append(("tenant-B-only" in r.text) == (wid == "wsB"))
                else:
                    assert r.status_code == 409, r.status_code
            return served
        results = poc.bounded_race(4, tab, timeout=300)
    flat = [ok for served in results for ok in served]
    assert flat and all(flat)  # every response that was served belonged to the workspace the tab declared


def test_e3_every_business_mutation_is_refused_even_for_an_owner(env, mode, monkeypatch):
    from api import deps
    from api.tests.test_workspace_context import _route_samples
    seed(env)
    _clear_throttle(env)
    monkeypatch.setattr(deps, "run_agent", lambda *a, **kw: pytest.fail("agent ran"))

    def fingerprint():
        out = {}
        with env.admin.connect() as c:
            for wid, ws in _SEEDED.items():
                q = wsg.quote_identifier(c, ws.name)
                for t in sorted(ae.WORKSPACE_RELATIONS):
                    out[(wid, t)] = c.execute(text(f"SELECT md5(coalesce(string_agg(x::text, '|' ORDER BY x::text), "
                                                   f"'')) FROM {q}.{wsg.quote_identifier(c, t)} x")).scalar()
        return out
    before = fingerprint()
    with _hosted(env, mode, monkeypatch) as (_runtime, app):
        c = _client(app)
        token, body = _login(c, "asha")
        refused = 0
        for method, sample, template in _route_samples():
            if wc.route_access(method, sample) is not None:
                continue
            r = _call(c, method, sample, token=token, csrf=body["csrf_token"], workspace="wsA", json_body={})
            assert r.status_code == 403 and r.json() == {"detail": wc.NOT_IN_HOSTED}, (method, template)
            refused += 1
        assert refused >= 20
    assert fingerprint() == before  # no business row changed in either tenant


def test_e4_a_cancelled_login_keeps_the_real_engines_open_until_its_worker_finishes(env, mode, monkeypatch):
    seed(env)
    _clear_throttle(env)
    with _hosted(env, mode, monkeypatch) as (runtime, app):
        hasher = runtime.authenticator.hasher
        entered, release = threading.Event(), threading.Event()

        def gate():
            hasher.gate = None
            entered.set()
            release.wait(60)
        hasher.gate = gate
        body = json.dumps({"username": "asha", "password": PW}).encode()
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
                 "scheme": "https", "path": "/auth/login", "raw_path": b"/auth/login", "query_string": b"",
                 "root_path": "", "headers": [(b"host", b"app.example.test"), (b"origin", ORIGIN.encode()),
                                              (b"content-type", b"application/json")],
                 "client": ("203.0.113.9", 5000), "server": ("app.example.test", 443), "app": app}
        out = {}

        async def drive():
            async def receive():
                return {"type": "http.request", "body": body, "more_body": False}

            async def send(_m):
                return None
            task = asyncio.create_task(app(scope, receive, send))
            for _ in range(600):
                if entered.is_set():
                    break
                await asyncio.sleep(0.05)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            out["in_flight"] = runtime.in_flight()
            out["closed"] = runtime.close(timeout=0.2)
        asyncio.run(drive())
        assert entered.is_set() and out == {"in_flight": 1, "closed": False} and runtime.owner_state == "open"
        release.set()
        assert runtime.drain(60) == 0


def test_e5_runtime_construction_fails_closed_and_closes_its_engines(env, monkeypatch):
    seed(env)
    n = next(_NAMES)
    made = []

    def engines():
        e = cp.HostedEngines(wsg.SharedEngines(env.new_engine(f"f{n}_{len(made)}_rt", "runtime-direct"),
                                               env.new_engine(f"f{n}_{len(made)}_ad", "admin")),
                             env.new_engine(f"f{n}_{len(made)}_ct", "control-direct"))
        made.append(e)
        return e
    with pytest.raises(ValueError):
        auth.build_hosted_runtime(engines, origins=auth.OriginPolicy([]))
    for grant, revoke, error in (
            (f"GRANT USAGE ON SCHEMA udyog_control TO {ae.RUNTIME}",
             f"REVOKE USAGE ON SCHEMA udyog_control FROM {ae.RUNTIME}", cp.InsufficientPrivileges),
            ("UPDATE udyog_control.control_meta SET value = '99'",  # newer than this code
             f"UPDATE udyog_control.control_meta SET value = '{cp.CONTROL_SCHEMA_VERSION}'", cp.ControlSchemaMismatch)):
        _admin_exec(env, grant)
        try:
            with pytest.raises(error):
                auth.build_hosted_runtime(engines, origins=auth.OriginPolicy([ORIGIN]))
            assert made[-1].closed  # every engine closed before the error propagated
        finally:
            _admin_exec(env, revoke)
    runtime = auth.build_hosted_runtime(engines, origins=auth.OriginPolicy([ORIGIN]))
    assert runtime.close(timeout=10) is True and made[-1].closed


# ================================================================ ZZ: final audit (collected last)
def test_zz_nothing_is_left_running_or_open(env):
    assert rt.live_worker_names() == [] and poc.busy_probes() == [] and poc.unresolved_releases() == {}
    assert poc.unresolved_disposals() == []
    time.sleep(0.5)
    a = ae.audit(env.admin)
    assert {k: a[k] for k in ("busy_backends", "open_xids", "prepared", "advisory_locks", "memberships")} == \
        {"busy_backends": 0, "open_xids": 0, "prepared": 0, "advisory_locks": 0, "memberships": 0}
    assert a["roles"] == ",".join(ae.EXPECTED_ROLES)
    assert set(env.tracker.records) == {cp.CONTROL_SCHEMA, *(ws.name for ws in _SEEDED.values())}
