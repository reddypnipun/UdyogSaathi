"""Batch 5.3c.3a: GENUINE restricted-role authentication and effective privileges, direct and through PgBouncer.
OWNER: Tarang.

OPT-IN, against the separate disposable environment ONLY (api/tests/rt_env.py documents the variables, the per-purpose
password files and the target verification): TEST_RT_ENABLED=1 (+ TEST_RT_POOLED_ENABLED=1 for the pooled targets),
TEST_RT_CREDENTIAL_DIR, TEST_RT_INSTANCE. TEST_POSTGRES_URL / TEST_PGBOUNCER_ENABLED are never read here.

Targets (every runtime engine logs in AS udyog_rt_runtime; no SET ROLE / SET LOCAL ROLE anywhere in a positive path):
  direct      production make_runtime_engine -> 127.0.0.1:55433/udyog_rt
  four        production make_runtime_engine -> PgBouncer 127.0.0.1:56433/udyog_rt         (4 backends, transaction)
  single      production make_runtime_engine -> PgBouncer 127.0.0.1:56433/udyog_rt_single  (1 backend, transaction)
  single_one  the single alias with ONE client connection (the reused one-connection cases)
Provisioning, catalogue inspection, snapshots and cleanup: the production make_admin_engine, direct, as udyog_rt_admin.

Evidence kinds, kept apart:
  A  AUTHENTICATION  who the server says the session is, how it got there, and what is refused at login
  B  PRIVILEGE       what that authenticated role can and cannot do (catalogue inspection + actual attempts)
  C  PRODUCTION      the reused store contract / isolation / seed / storage cases, request-scoped resolution,
                     rollback, and ONE production-agent smoke case, all on the genuine login
  Z  AUDITS (last)   no role switch, no DDL, driver settings, statement audit, post-probe identity, backend hygiene

Deliberately failing probes run on separate, UNWATCHED NullPool engines (env.probe_engine) and raw psycopg logins
(rt.attempt_login); the positive engines' audits therefore stay meaningful.
"""
from __future__ import annotations

import os
import types
from dataclasses import asdict
from types import SimpleNamespace

import psycopg
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, ProgrammingError

import agent.llm
import api.store_sql as sq
import api.workspace_context as wc
import api.workspace_storage as wsg
from agent.llm import FakeLLM
from agent.tests.test_business_identity import DATA, NAMES, quote_event, quote_script
from api.store_sql import SEED, SqlStore, WorkspaceSchema
from api.tests import rt_env as rt
from api.tests import test_pg_workspace_poc as base
from api.tests import test_store_contract as contract
from api.tests import test_workspace_storage_pg as storage
from api.tests import workspace_poc as poc
from api.tests.test_workspace_agent_pg import (OWNER, SENTINEL_OWNER, SENTINEL_UNIT, TOKENS, _fill, _records,
                                               hosted_agent_run)
from api.tests.test_workspace_context import DictDirectory, TokenMembership
from api.tests.test_workspace_integration_pg import _tripwires


def rt_requested(env=os.environ) -> bool:
    """Collection-time switch only (a non-empty value). The fixture then validates strictly: anything but exactly 1,
    or any other configuration problem, FAILS instead of skipping."""
    return bool((env.get(rt.ENABLE_VAR) or "").strip())


pytestmark = pytest.mark.skipif(not rt_requested(), reason="opt-in: needs TEST_RT_ENABLED=1 and the restricted-runtime "
                                                           "environment (Batch 5.3c.3a)")

ALL3 = ["direct", "four", "single"]
POOLED = ["four", "single"]
SEED_PARTIES = storage.SEED_PARTIES
STORE_TABLES = storage.STORE_TABLES


# ================================================================ environment
@pytest.fixture(scope="module")
def rtenv():
    cfg = rt.load_config()  # UnsafeTarget (an error, not a skip) on anything malformed
    if cfg is None:
        pytest.skip(f"{rt.ENABLE_VAR} is not set")
    with rt.open_environment(cfg) as env:  # identity of every enabled target verified BEFORE anything can write
        env.refused_at_start, env.joins_at_start = len(rt.DISPOSAL_REFUSED), len(rt.JOIN_TIMEOUTS)
        if cfg.pooled:
            for alias, name in (("udyog_rt", "sweep_four"), ("udyog_rt_single", "sweep_single")):
                with poc.sanitized_setup(f"hygiene sweep before ({alias})"):
                    rows = poc.backend_hygiene_sweep(env.runtimes[name], rt.POOL_ALIASES[alias])
                env.hygiene_before[alias] = poc.hygiene_problems(
                    rows, expected_search_path=rt.EXPECTED_SEARCH_PATH, expected_user=rt.RUNTIME,
                    expected_backends=rt.POOL_ALIASES[alias])
        yield env
    assert env.report is not None and env.report.status == "clean", f"cleanup report: {asdict(env.report)}"
    assert env.report.run_id == cfg.run_id and env.report.join_timeouts == []


@pytest.fixture(autouse=True, scope="module")
def _reused_threads_are_registered_and_bounded():
    """Reused tests: base.race -> poc.bounded_race (registered, one deadline); the contract module's raw threads ->
    rt.RegisteredThread (registered, bounded join). Undone after this module; the shared files are not changed."""
    mp = pytest.MonkeyPatch()
    mp.setattr(base, "race", lambda n, fn, timeout=60: poc.bounded_race(n, fn, timeout=timeout))
    mp.setattr(contract, "threading", rt.registered_threading_namespace())
    yield
    mp.undo()


@pytest.fixture(autouse=True)
def _no_straggler_from_an_earlier_test():
    stragglers = rt.live_worker_names()
    if stragglers:
        pytest.fail(f"refused to start: registered worker(s) from an earlier test still running {stragglers}")
    joins = len(rt.JOIN_TIMEOUTS)
    yield
    # Independent of the test's own assertions: a test that leaves a registered worker running, or whose join timed
    # out, is an ERROR here even if its assertions passed (a timed-out join is never proof of completion).
    left, timed_out = rt.live_worker_names(), rt.JOIN_TIMEOUTS[joins:]
    if left or timed_out:
        pytest.fail(f"registered worker(s) still running after the test {left}; timed-out joins {timed_out}")


class PG:
    """The `pg` object the reused tests expect. .engine = the ADMIN engine (snapshots and inspection only);
    .runtime = the genuine runtime engine under test."""

    def __init__(self, env: rt.RtEnv, name: str):
        self.env, self.name = env, name
        self.kind = "direct" if name == "direct" else "pooled"
        self.engine = self.admin = env.admin
        self.runtime = env.runtimes[name]
        self.tracker, self.role = env.tracker, rt.RUNTIME


@pytest.fixture
def pg(request, rtenv):
    name = getattr(request, "param", "direct")
    if name in rt.POOLED_NAMES and not rtenv.pooled:
        pytest.skip(f"{rt.POOLED_VAR}=1 is not set")
    return PG(rtenv, name)


def _provision(pg_, *, seed=True, granted=True) -> WorkspaceSchema:
    ws = WorkspaceSchema(pg_.tracker.new_schema())  # generated + recorded by the tracker
    wsg.provision_workspace_schema(pg_.admin, ws, runtime_role=rt.RUNTIME if granted else None,
                                   seed_path=SEED if seed else None)
    return ws


@pytest.fixture
def make_ws(pg):
    made = []

    def make(*, seed=True, owner_phone="", engine=None, runtime_role="granted"):
        ws = _provision(pg, seed=seed, granted=runtime_role == "granted")
        made.append(ws.name)
        return SqlStore.for_workspace(engine or pg.runtime, ws, owner_phone=owner_phone)
    yield make
    for name in made:
        pg.tracker.drop_schema(name)


@pytest.fixture
def store(pg, make_ws, monkeypatch):
    monkeypatch.delenv("OWNER_PHONE", raising=False)
    s, bystander = make_ws(owner_phone=""), make_ws()
    before = poc.snapshot(pg.engine, bystander.schema)
    yield s
    assert poc.snapshot(pg.engine, bystander.schema) == before, "the bystander workspace changed"


@pytest.fixture
def owned(pg, make_ws, monkeypatch):
    monkeypatch.setenv("OWNER_PHONE", base.OWNER)
    s, bystander = make_ws(owner_phone=base.OWNER), make_ws()
    before = poc.snapshot(pg.engine, bystander.schema)
    yield s
    assert poc.snapshot(pg.engine, bystander.schema) == before, "the bystander workspace changed"


@pytest.fixture
def one_conn_engine(pg):
    if pg.kind == "direct":
        e = pg.env.extra_runtime_engine("direct", pool_size=1, max_overflow=0, pool_timeout=20)
        rt.guard_disposal({"direct_one_conn": e})
        yield e
        e.dispose()
    else:
        yield pg.env.runtimes["single_one"]


# ================================================================ C: reused production cases (registered, renamed)
def _clone(fn, name):
    g = types.FunctionType(fn.__code__, fn.__globals__, name, fn.__defaults__, fn.__closure__)
    g.__kwdefaults__, g.__qualname__, g.__module__, g.__doc__ = fn.__kwdefaults__, name, __name__, fn.__doc__
    for k, v in fn.__dict__.items():
        if k == "pytestmark":  # keep the case's own parametrisation; drop any earlier `pg` targets
            v = [m for m in v if not (m.name == "parametrize" and "pg" in [a.strip() for a in str(m.args[0]).split(",")])]
        g.__dict__[k] = list(v) if isinstance(v, list) else v
    return g


REGISTERED: dict[str, str] = {}


def _register(prefix: str, fn, targets) -> None:
    name = prefix + fn.__name__[len("test_"):]
    assert name.startswith("test_rt_") and name not in globals(), name
    globals()[name] = pytest.mark.parametrize("pg", targets, indirect=True)(_clone(fn, name))
    REGISTERED[name] = fn.__name__


for _n in base.P1_CONTRACT_TESTS:  # 42 functions = 50 cases with their own parametrisation
    _register("test_rt_contract__", getattr(contract, _n), ALL3)
for _n in storage.P1_EXTRAS:  # + 4 protocol extras = 54 cases per target
    _register("test_rt_contract_extra__", getattr(base, _n), ALL3)
for _n in storage.ISOLATION_TESTS:  # identical ids; exactly-one-winner concurrency per workspace
    _register("test_rt_isolation__", getattr(base, _n), ALL3)
for _n in storage.P4_TESTS:  # one client connection alternating workspaces, rollbacks, contention
    _register("test_rt_one_conn__", getattr(base, _n), ["direct", "single_one"])
for _n in storage.P8_TESTS:  # independent counters and seed markers; concurrent seeding
    _register("test_rt_seed__", getattr(base, _n), ["direct", "four"])
for _fn in (storage.test_ws_s3_concurrent_workspaces_never_cross_and_every_map_is_fresh_and_checked,
            storage.test_ws_s7_seed_path_none_gives_tables_and_counter_only_and_runtime_seeding_is_idempotent,
            storage.test_ws_s8_a_workspace_store_close_never_disposes_the_shared_runtime_engine):
    _register("test_rt_storage__", _fn, ALL3)

EXPECTED_REUSED = (len(base.P1_CONTRACT_TESTS) + len(storage.P1_EXTRAS) + len(storage.ISOLATION_TESTS)
                   + len(storage.P4_TESTS) + len(storage.P8_TESTS) + 3)


def test_rt_registry_is_exact_and_nothing_is_collected_twice():
    assert len(base.P1_CONTRACT_TESTS) == 42 and len(REGISTERED) == EXPECTED_REUSED
    assert not [n for n in globals() if n.startswith("test_") and not n.startswith("test_rt_")]


@pytest.mark.parametrize("pg", ALL3, indirect=True)
def test_rt_registered_cases_run_on_the_production_store_and_the_genuine_engine(pg, make_ws):
    s = make_ws()
    assert type(s) is SqlStore and s.workspace is not None and s._owns_engine is False
    assert sq.engine_role(s.engine) == sq.RUNTIME_ENGINE and s.engine is pg.runtime
    assert rt.simulation_listeners(pg.runtime) == []


# ================================================================ helpers
def _sqlstate(e: DBAPIError):
    return getattr(getattr(e, "orig", None), "sqlstate", None)


def _refused(engine, sql: str, state: str, *, in_tx: bool = True) -> None:
    """Run ONE deliberately forbidden statement on its own connection; it must fail with `state`."""
    with engine.connect() as c:
        with pytest.raises(DBAPIError) as e:
            if in_tx:
                with c.begin():
                    c.execute(text(sql))
            else:
                c.execute(text(sql))
        assert _sqlstate(e.value) == state, (sql.split()[0], _sqlstate(e.value))


@pytest.fixture
def probe(pg):
    e = pg.env.probe_engine(pg.name)
    yield e
    e.dispose()


def _admin_scalar(env, sql: str, **params):
    with env.admin.connect() as c:
        return c.execute(text(sql), params).scalar()


def _admin_rows(env, sql: str, **params):
    with env.admin.connect() as c:
        return [tuple(r) for r in c.execute(text(sql), params).all()]


# ================================================================ A: authentication evidence
@pytest.mark.parametrize("pg", ALL3, indirect=True)
def test_rt_a1_a2_a3_the_runtime_logs_in_as_the_restricted_role_on_the_verified_target(pg, rtenv):
    idn = rt.read_identity(pg.runtime)
    assert (idn.session_user, idn.current_user) == (rt.RUNTIME, rt.RUNTIME) and idn.session_user != rt.ADMIN
    assert idn.database == rt.DATABASE and idn.marker == rt.expected_marker(rtenv.cfg.instance)
    assert idn.started == rtenv.identities["admin"].started and idn.server_port == rt.SERVER_PORT
    assert rtenv.identities["admin"].session_user == rt.ADMIN  # the admin engine is a different login
    with pg.runtime.connect() as c:
        attrs = c.execute(text("SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls "
                               "FROM pg_roles WHERE rolname = session_user")).one()
    assert not any(attrs)
    assert rt.simulation_listeners(pg.runtime) == []  # no SET LOCAL ROLE listener on a positive engine


@pytest.mark.parametrize("target", ["direct", "four", "single"])
def test_rt_a5_a_wrong_runtime_password_is_refused_without_fallback(rtenv, target):
    if target != "direct" and not rtenv.pooled:
        pytest.skip(f"{rt.POOLED_VAR}=1 is not set")
    port, db = {"direct": (rt.DIRECT_PORT, rt.DATABASE), "four": (rt.POOLED_PORT, "udyog_rt"),
                "single": (rt.POOLED_PORT, "udyog_rt_single")}[target]
    out = rt.attempt_login(rt.synthetic_url(rt.RUNTIME, port, db), "synthetic")
    assert out.ok is False and out.category == "password-failed", out


def test_rt_a6_the_administrator_cannot_log_in_through_pgbouncer(rtenv):
    """Synthetic wrong password only (the real admin password is never sent to PgBouncer). Rejection + no admin pool,
    no forced user, and (A8) no admin backend behind PgBouncer; the userlist content is checked by the runbook (R7)."""
    if not rtenv.pooled:
        pytest.skip(f"{rt.POOLED_VAR}=1 is not set")
    for alias in rt.POOL_ALIASES:
        out = rt.attempt_login(rt.synthetic_url(rt.ADMIN, rt.POOLED_PORT, alias), "synthetic")
        assert out.ok is False and out.category == "password-failed", out
    with rt.console(rtenv.cfg) as show:
        pools = show("SHOW POOLS")
        dbs = show("SHOW DATABASES")
    assert not [p for p in pools if p.get("user") == rt.ADMIN]
    for d in dbs:
        if d.get("name") in rt.POOL_ALIASES:
            assert d.get("force_user") in (None, ""), d.get("name")  # PgBouncer logs in as the client's own role


def test_rt_a7_only_the_two_aliases_exist_and_an_unlisted_database_is_refused(rtenv):
    if not rtenv.pooled:
        pytest.skip(f"{rt.POOLED_VAR}=1 is not set")
    with rt.console(rtenv.cfg) as show:
        names = sorted(d["name"] for d in show("SHOW DATABASES"))
    assert names == sorted([*rt.POOL_ALIASES, rt.CONSOLE_DB])
    out = rt.attempt_login(rt.runtime_unlisted_alias_url(rtenv.cfg), "runtime-unlisted-alias", rtenv.cfg)
    assert out.ok is False and out.category == "no-such-database", out


def test_rt_a8_every_pooled_backend_is_the_runtime_role_and_no_admin_backend_is_pooled(rtenv):
    if not rtenv.pooled:
        pytest.skip(f"{rt.POOLED_VAR}=1 is not set")
    for name in ("four", "single"):
        with rtenv.runtimes[name].connect() as c:
            with c.begin():
                bouncer = c.execute(text("SELECT inet_client_addr()::text")).scalar_one()
    rows = _admin_rows(rtenv, "SELECT usename::text, count(*) FROM pg_stat_activity WHERE datname = :d AND "
                              "client_addr = CAST(:a AS inet) AND backend_type = 'client backend' GROUP BY usename",
                       d=rt.DATABASE, a=bouncer)
    assert rows and {u for u, _n in rows} == {rt.RUNTIME}, [u for u, _n in rows]
    with rt.console(rtenv.cfg) as show:
        servers = [s for s in show("SHOW SERVERS") if s.get("database") in rt.POOL_ALIASES]
        clients = [c for c in show("SHOW CLIENTS") if c.get("database") in rt.POOL_ALIASES]
        pools = [p for p in show("SHOW POOLS") if p.get("database") in rt.POOL_ALIASES]
    assert servers and {s["user"] for s in servers} == {rt.RUNTIME}
    assert {c["user"] for c in clients} <= {rt.RUNTIME}
    assert {p["user"] for p in pools} == {rt.RUNTIME}


def test_rt_a10_effective_pgbouncer_configuration(rtenv):
    if not rtenv.pooled:
        pytest.skip(f"{rt.POOLED_VAR}=1 is not set")
    with rt.console(rtenv.cfg) as show:
        conf = poc.config_map(show("SHOW CONFIG"))
        version = " ".join(str(v) for r in show("SHOW VERSION") for v in r.values())
        dbs = {d["name"]: d for d in show("SHOW DATABASES")}
    assert "1.26.1" in version
    for key, want in (("pool_mode", "transaction"), ("auth_type", "scram-sha-256"), ("admin_users", ""),
                      ("stats_users", rt.STATS), ("max_prepared_statements", "0"), ("server_reset_query", ""),
                      ("default_pool_size", "4"), ("reserve_pool_size", "0"), ("min_pool_size", "0"),
                      ("query_wait_timeout", "30"), ("auth_user", "")):
        if key in conf:
            assert conf[key] == want, key
        else:
            assert key == "auth_user", f"{key} missing from SHOW CONFIG"
    for alias, size in rt.POOL_ALIASES.items():
        assert int(dbs[alias]["pool_size"]) == size and dbs[alias]["pool_mode"] == "transaction"
        assert dbs[alias]["database"] == rt.DATABASE and int(dbs[alias]["port"]) == rt.SERVER_PORT


def test_rt_a11_the_stats_user_reads_the_console_but_cannot_open_a_database_session(rtenv):
    """Console: read-only SHOW works, an admin console command is refused. Database: the NOLOGIN role is refused
    directly; through PgBouncer its server login fails (PgBouncer accepts the client, PostgreSQL refuses the role)."""
    if not rtenv.pooled:
        pytest.skip(f"{rt.POOLED_VAR}=1 is not set")
    with rt.console(rtenv.cfg) as show:
        assert show("SHOW VERSION")
    assert rt.console_refuses_admin_command(rtenv.cfg) is True
    direct = rt.attempt_login(rt.stats_session_url(rtenv.cfg, rt.DIRECT_PORT), "stats-session", rtenv.cfg)
    assert direct.ok is False and direct.category == "nologin", direct
    pooled = rt.attempt_login(rt.stats_session_url(rtenv.cfg, rt.POOLED_PORT), "stats-session", rtenv.cfg)
    assert pooled.ok is False and pooled.category in ("nologin", "pooler-server-login-failing"), pooled
    assert _admin_scalar(rtenv, "SELECT count(*) FROM pg_stat_activity WHERE usename = :u", u=rt.STATS) == 0


# ================================================================ B: effective privileges
@pytest.mark.parametrize("pg", ALL3, indirect=True)
def test_rt_b1_the_production_restriction_check_passes_with_no_problem_and_no_warning(pg):
    """api.workspace_storage.verify_runtime_restrictions on the GENUINE login (the 5.3a pooled run reported a role
    switch here). TEMPORARY was revoked from PUBLIC, so its warning is gone too."""
    report = wsg.verify_runtime_restrictions(pg.runtime)
    assert report.user == rt.RUNTIME and report.problems == () and report.warnings == ()
    with pg.runtime.connect() as c:
        with c.begin():
            path, schemas = c.execute(text("SELECT current_setting('search_path'), current_schemas(false)")).one()
    assert path == rt.EXPECTED_SEARCH_PATH and list(schemas) == []


def test_rt_b2_role_attributes_memberships_and_the_database_specific_search_path(rtenv):
    r = _admin_rows(rtenv, "SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls, rolcanlogin, "
                           "rolinherit FROM pg_roles WHERE rolname = :r", r=rt.RUNTIME)
    assert r == [(False, False, False, False, False, True, False)]
    s = _admin_rows(rtenv, "SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls, rolcanlogin "
                           "FROM pg_roles WHERE rolname = :r", r=rt.STATS)
    assert s == [(False, False, False, False, False, False)]
    assert _admin_scalar(rtenv, "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member "
                                "WHERE r.rolname = :r", r=rt.RUNTIME) == 0
    settings = _admin_rows(rtenv, "SELECT coalesce(d.datname::text, '<all databases>'), s.setconfig FROM "
                                  "pg_db_role_setting s LEFT JOIN pg_database d ON d.oid = s.setdatabase "
                                  "WHERE s.setrole = (SELECT oid FROM pg_roles WHERE rolname = :r)", r=rt.RUNTIME)
    assert len(settings) == 1 and settings[0][0] == rt.DATABASE
    assert list(settings[0][1]) in (['search_path=""'], ["search_path=''"]), "unexpected role-level settings"
    for priv in ("MEMBER", "USAGE", "SET"):
        assert _admin_scalar(rtenv, "SELECT pg_has_role(:r, :a, :p)", r=rt.RUNTIME, a=rt.ADMIN, p=priv) is False


@pytest.mark.parametrize("pg", ALL3, indirect=True)
def test_rt_b3_the_runtime_cannot_assume_the_administrator(pg, probe):
    if pg.kind == "direct":  # session-level on a dedicated NullPool connection that is closed afterwards
        _refused(probe, f"SET ROLE {rt.ADMIN}", "42501", in_tx=False)
        _refused(probe, f"SET SESSION AUTHORIZATION {rt.ADMIN}", "42501", in_tx=False)
    _refused(probe, f"SET LOCAL ROLE {rt.ADMIN}", "42501")  # transaction-scoped: safe through the pooler
    assert rt.read_identity(pg.runtime).current_user == rt.RUNTIME


@pytest.mark.parametrize("pg", ALL3, indirect=True)
def test_rt_b4_temporary_objects_are_denied_by_privilege_and_in_practice(pg, probe, rtenv):
    datacl_set = _admin_scalar(rtenv, "SELECT datacl IS NOT NULL FROM pg_database WHERE datname = :d", d=rt.DATABASE)
    assert datacl_set is True  # NULL would mean the default ACL (PUBLIC has TEMPORARY)
    temp_grants = _admin_scalar(
        rtenv, "SELECT count(*) FROM pg_database d, aclexplode(d.datacl) a WHERE d.datname = :d AND "
               "a.privilege_type = 'TEMPORARY' AND (a.grantee = 0 OR a.grantee = (SELECT oid FROM pg_roles "
               "WHERE rolname = :r))", d=rt.DATABASE, r=rt.RUNTIME)
    assert temp_grants == 0
    assert _admin_scalar(rtenv, "SELECT has_database_privilege(:r, :d, 'TEMPORARY')", r=rt.RUNTIME,
                         d=rt.DATABASE) is False
    with probe.connect() as c:
        with c.begin():
            assert c.execute(text("SELECT has_database_privilege(current_database(), 'TEMPORARY')")).scalar() is False
    _refused(probe, "CREATE TEMP TABLE rt_temp_probe (a int)", "42501")
    _refused(probe, "CREATE TEMPORARY SEQUENCE rt_temp_seq", "42501")
    with probe.connect() as c:
        with c.begin():
            assert c.execute(text("SELECT pg_my_temp_schema()::oid::bigint")).scalar() == 0
    assert _admin_scalar(rtenv, "SELECT count(*) FROM pg_class WHERE relpersistence = 't' AND relowner = "
                                "(SELECT oid FROM pg_roles WHERE rolname = :r)", r=rt.RUNTIME) == 0


def test_rt_b4_admin_positive_control_the_same_temporary_statement_is_valid(rtenv):
    with rtenv.admin.connect() as c:
        tx = c.begin()
        try:
            c.execute(text("CREATE TEMP TABLE rt_temp_probe (a int) ON COMMIT DROP"))
            c.execute(text("INSERT INTO rt_temp_probe VALUES (1)"))
            assert c.execute(text("SELECT count(*) FROM rt_temp_probe")).scalar() == 1
        finally:
            tx.rollback()


@pytest.mark.parametrize("pg", ALL3, indirect=True)
def test_rt_b5_b6_no_schema_no_public_objects_and_no_workspace_ddl(pg, probe, make_ws):
    s = make_ws(seed=False)
    q = poc.quote_ident(s.schema)
    for sql in (f"CREATE SCHEMA {poc.quote_ident(poc.new_workspace_schema())}",
                "CREATE TABLE public.rt_intruder (a int)",
                f"CREATE TABLE {q}.rt_intruder (a int)",
                f"ALTER TABLE {q}.parties ADD COLUMN rt_intruder int",
                f"CREATE INDEX rt_intruder_idx ON {q}.parties (name)",
                f"DROP TABLE {q}.owner_outbox",
                f"DROP SCHEMA {q} CASCADE",
                f"TRUNCATE {q}.owner_outbox",
                f"DELETE FROM {q}.parties"):
        _refused(probe, sql, "42501")
    assert [p.id for p in SqlStore.for_workspace(pg.runtime, s.workspace).list_parties()] == []  # still intact


def test_rt_b7_b8_the_runtime_holds_exactly_the_intended_grants_and_owns_nothing(rtenv):
    env = rtenv
    pg_ = SimpleNamespace(admin=env.admin, tracker=env.tracker)
    granted, ungranted = _provision(pg_), _provision(pg_, granted=False)
    try:
        rel = _admin_rows(env, """
            SELECT n.nspname::text, c.relname::text, c.relkind::text, a.privilege_type::text,
                   (a.grantee = 0) AS to_public
              FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace, aclexplode(c.relacl) a
             WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
               AND (a.grantee = 0 OR a.grantee = (SELECT oid FROM pg_roles WHERE rolname = :r))""", r=rt.RUNTIME)
        nsp = _admin_rows(env, """
            SELECT n.nspname::text, a.privilege_type::text, (a.grantee = 0) AS to_public
              FROM pg_namespace n, aclexplode(n.nspacl) a
             WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
               AND (a.grantee = 0 OR a.grantee = (SELECT oid FROM pg_roles WHERE rolname = :r))""", r=rt.RUNTIME)
        db = _admin_rows(env, """
            SELECT d.datname::text, a.privilege_type::text, (a.grantee = 0) AS to_public
              FROM pg_database d, aclexplode(d.datacl) a
             WHERE d.datallowconn
               AND (a.grantee = 0 OR a.grantee = (SELECT oid FROM pg_roles WHERE rolname = :r))""", r=rt.RUNTIME)
        default_acl_dbs = _admin_scalar(env, "SELECT count(*) FROM pg_database WHERE datallowconn AND datacl IS NULL")
        defaults = _admin_scalar(env, "SELECT count(*) FROM pg_default_acl d, aclexplode(d.defaclacl) a WHERE "
                                      "a.grantee = 0 OR a.grantee = (SELECT oid FROM pg_roles WHERE rolname = :r)",
                                 r=rt.RUNTIME)
        columns = _admin_scalar(env, "SELECT count(*) FROM pg_attribute t, aclexplode(t.attacl) a WHERE "
                                     "a.grantee = (SELECT oid FROM pg_roles WHERE rolname = :r)", r=rt.RUNTIME)
    finally:
        env.tracker.drop_schema(granted.name)
        env.tracker.drop_schema(ungranted.name)
    usage = {s for s, p, pub in nsp if not pub and p == "USAGE"}
    assert granted.name in usage and ungranted.name not in usage
    assert all(s.startswith("ws_") for s in usage)  # USAGE only ever on workspace schemas
    assert [(s, p) for s, p, pub in nsp if pub] in ([], [("public", "USAGE")])  # PG16 default public USAGE only
    assert not [(s, p) for s, p, pub in nsp if not pub and p != "USAGE"]
    assert not [r for r in rel if r[4]]  # nothing on any relation for PUBLIC
    by_rel: dict = {}
    for s, name, kind, priv, _pub in rel:
        by_rel.setdefault((s, name, kind), set()).add(priv)
    assert all(s in usage for s, _n, _k in by_rel)  # never a grant outside a granted workspace schema
    for (s, name, kind), privs in by_rel.items():
        want = {"SELECT", "INSERT", "UPDATE"} if kind in ("r", "p") else {"USAGE"}
        assert privs == want, (s, name, kind, sorted(privs))
    mine = {(n, k) for s, n, k in by_rel if s == granted.name}
    assert {n for n, k in mine if k in ("r", "p")} == set(STORE_TABLES) and any(k == "S" for _n, k in mine)
    # PUBLIC: nothing on any connectable database (template0 refuses every connection: datallowconn is false), and no
    # connectable database is left on the default ACL (NULL = PUBLIC CONNECT and TEMPORARY)
    assert sorted((d, p) for d, p, pub in db) == [(rt.DATABASE, "CONNECT")] and default_acl_dbs == 0
    assert defaults == 0 and columns == 0
    owned = _admin_rows(env, "SELECT (SELECT count(*) FROM pg_namespace WHERE nspowner = r.oid), (SELECT count(*) "
                             "FROM pg_class WHERE relowner = r.oid) FROM pg_roles r WHERE rolname = :r", r=rt.RUNTIME)
    assert owned == [(0, 0)]


@pytest.mark.parametrize("pg", ALL3, indirect=True)
def test_rt_b9_an_ungranted_workspace_is_refused(pg, make_ws):
    ungranted = make_ws(runtime_role=None)
    with pytest.raises(ProgrammingError) as e:
        ungranted.list_parties()
    assert isinstance(e.value.orig, psycopg.errors.InsufficientPrivilege)


@pytest.mark.parametrize("database", rt.DENIED_DATABASES)
def test_rt_b10_valid_runtime_authentication_is_refused_connect_on_other_databases(rtenv, database):
    """The runtime password file has exact entries for these databases, so authentication itself succeeds and the
    refusal is the missing CONNECT privilege (not a missing or wrong password)."""
    out = rt.attempt_login(rt.runtime_denied_db_url(rtenv.cfg, database), "runtime-denied-db", rtenv.cfg)
    assert out.ok is False and out.category == "connect-denied", out
    assert _admin_scalar(rtenv, "SELECT has_database_privilege(:r, :d, 'CONNECT')", r=rt.RUNTIME, d=database) is False


@pytest.mark.parametrize("pg", ALL3, indirect=True)
def test_rt_b11_untranslated_statements_reach_no_workspace(pg, probe, make_ws):
    make_ws()
    with probe.connect() as c:
        with pytest.raises(ProgrammingError) as e:
            c.execute(select(sq.meta))
    assert isinstance(e.value.orig, psycopg.errors.UndefinedTable)


# ================================================================ C: request-scoped resolution, rollback, agent smoke
_WS: dict = {}


def _workspaces(pg_) -> SimpleNamespace:
    """A, B (same record ids, different data) and C (A's data; a bystander never run), provisioned once."""
    got = _WS.get(id(pg_.env))
    if got is not None:
        return got
    a, b, c = _provision(pg_), _provision(pg_), _provision(pg_)
    _fill(SqlStore.for_workspace(pg_.runtime, a, owner_phone=OWNER["A"]), "A")
    _fill(SqlStore.for_workspace(pg_.runtime, b, owner_phone=OWNER["B"]), "B")
    _fill(SqlStore.for_workspace(pg_.runtime, c, owner_phone=OWNER["C"]), "A")
    got = _WS[id(pg_.env)] = SimpleNamespace(A=a, B=b, C=c)
    return got


def _request(token: str) -> wc.HostedRequest:
    return wc.HostedRequest("GET", "/enquiries", ((b"authorization", f"Bearer {token}".encode()),))


@pytest.mark.parametrize("pg", ALL3, indirect=True)
def test_rt_c1_request_scopes_resolve_each_trusted_record_to_its_own_schema(pg):
    ws = _workspaces(pg)
    ghost = WorkspaceSchema.generate()  # a well-formed schema that was never provisioned
    records = {**_records(ws), "wsGhost": wc.WorkspaceRecord("wsGhost", ghost, wc.WorkspaceConfig())}
    runtime = wc.HostedRuntime(membership=TokenMembership({**TOKENS, "token-ghost": "wsGhost"}),
                               directory=DictDirectory(records), stores=wc.SqlStoreResolver(pg.runtime))
    try:
        for w in "AB":
            scope = runtime.open_scope(_request({"A": "token-a", "B": "token-b"}[w]))
            with wc.workspace_scope(scope):
                s = wc.require_scope().store
                assert s.schema == getattr(ws, w).name and s.engine is pg.runtime
                assert s.get_party("p_buyer").name == DATA[w]["buyer"]  # same id, this workspace's row
            scope.close()
            with pytest.raises(wc.WorkspaceContextClosed):
                with wc.workspace_scope(scope):
                    wc.require_scope()
        with pytest.raises(wc.WorkspaceContextMissing):
            wc.require_scope()
        with pytest.raises(wc.WorkspaceAccessRefused):
            runtime.open_scope(_request("token-unknown"))
        with pytest.raises(wc.WorkspaceAccessRefused):
            runtime.open_scope(wc.HostedRequest("GET", "/enquiries", ()))
        with pytest.raises(wc.WorkspaceUnavailable):
            runtime.open_scope(_request("token-ghost"))
        assert _admin_scalar(pg.env, "SELECT count(*) FROM pg_namespace WHERE nspname = :n", n=ghost.name) == 0
    finally:
        runtime.close()
    assert pg.runtime.pool.checkedout() == 0


@pytest.mark.parametrize("pg", ALL3, indirect=True)
def test_rt_c2_an_exception_inside_a_store_transaction_rolls_back_and_the_next_operation_is_clean(pg, make_ws):
    s = make_ws(seed=False)
    with pytest.raises(RuntimeError):
        with s._write() as c:
            c.execute(sq.meta.insert().values(key="rt_probe", value="never committed"))
            raise RuntimeError("abort mid-transaction")
    with s._read() as c:
        assert c.execute(select(sq.meta.c.key).where(sq.meta.c.key == "rt_probe")).first() is None
    s.outbox_owner("after the rollback", "run_rt")
    assert s.owner_messages() == ["after the rollback"] and pg.runtime.pool.checkedout() == 0


def test_rt_c3_agent_smoke_drafts_one_pending_approval_under_the_trusted_identity_on_the_genuine_four_pool(
        rtenv, monkeypatch):
    """ONE production-agent case (the 5.3c.2 pattern): trusted record -> scope -> identity from that record ->
    run_agent with FakeLLM, through the restricted login on the four-backend pool. Nothing is approved or sent."""
    if not rtenv.pooled:
        pytest.skip(f"{rt.POOLED_VAR}=1 is not set")
    pg_ = PG(rtenv, "four")
    ws = _workspaces(pg_)
    assert wc.HOSTED_ACTIVATION_ENABLED is False
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setenv("UNIT_NAME", SENTINEL_UNIT)
    monkeypatch.setenv("OWNER_PHONE", SENTINEL_OWNER)
    _tripwires(monkeypatch)  # WhatsApp sends, outbound HTTP, approvals.decide / settlement, manual links

    def no_provider(*_a, **_kw):
        raise AssertionError("a real model provider was constructed")
    monkeypatch.setattr(agent.llm.GeminiLLM, "__init__", no_provider)
    before = {w: repr(poc.snapshot(rtenv.admin, getattr(ws, w).name)) for w in "BC"}
    switches = rtenv.role_watch.switches
    runtime = wc.HostedRuntime(membership=TokenMembership(TOKENS), directory=DictDirectory(_records(ws)),
                               stores=wc.SqlStoreResolver(pg_.runtime))
    try:
        got = hosted_agent_run(runtime, "token-a", quote_event("A"), FakeLLM(quote_script()))
    finally:
        runtime.close()
    run = got["run"]
    assert run.status == "waiting_approval" and got["identity_after"] is None and got["scope_after"] is None
    assert got["owner"] == OWNER["A"] != SENTINEL_OWNER
    store = SqlStore.for_workspace(pg_.runtime, ws.A, owner_phone=OWNER["A"])
    (a,) = [x for x in store.list_approvals() if x.run_id == run.id]
    assert a.action == "send_quote" and a.status.value == "pending" and a.to_party_id == "p_buyer"
    assert a.preview_text.startswith(f"Namaste {DATA['A']['buyer']} ji. Quotation from {NAMES['A']}:\n")
    assert NAMES["B"] not in a.preview_text and SENTINEL_UNIT not in a.preview_text
    assert {w: repr(poc.snapshot(rtenv.admin, getattr(ws, w).name)) for w in "BC"} == before
    assert rtenv.role_watch.switches == switches and rt.read_identity(pg_.runtime).session_user == rt.RUNTIME
    assert pg_.runtime.pool.checkedout() == 0


# ================================================================ Z: audits and hygiene (LAST)
_IDLE_IN_TX = ("SELECT count(*) FROM pg_stat_activity WHERE datname = :d AND pid <> pg_backend_pid() "
               "AND state LIKE 'idle in transaction%'")


def _reverify(env) -> None:
    targets = {k: v for k, v in rt.IDENTITY_TARGETS.items() if v == "admin" or v in env.runtimes}
    rt.verify_targets(env.cfg.instance,
                      {k: (lambda e=(env.admin if v == "admin" else env.runtimes[v]): rt.read_identity(e))
                       for k, v in targets.items()},
                      {k: (rt.ADMIN if v == "admin" else rt.RUNTIME) for k, v in targets.items()})


def test_rt_zz_direct_audits_and_post_probe_identity(rtenv):
    assert rtenv.role_watch.count > 0 and rtenv.role_watch.switches == 0  # A4: no role switch, ever
    assert rtenv.ddl.count > 0 and rtenv.ddl.violations == []  # no DDL from any positive runtime engine
    assert rtenv.driver_audit.checked > 0 and rtenv.driver_audit.violations == []
    assert rtenv.recorder.count > 0 and rtenv.recorder.violations == []
    assert all(rt.simulation_listeners(e) == [] for e in rtenv.runtimes.values())
    _reverify(rtenv)  # every enabled target, after all probes
    rows = poc.backend_hygiene_sweep(rtenv.runtimes["direct"], 1)
    assert poc.hygiene_problems(rows, expected_search_path=rt.EXPECTED_SEARCH_PATH, expected_user=rt.RUNTIME) == []
    assert rtenv.runtimes["direct"].pool.checkedout() == 0
    assert _admin_scalar(rtenv, _IDLE_IN_TX, d=rt.DATABASE) == 0
    assert _admin_scalar(rtenv, "SELECT count(*) FROM pg_class WHERE relpersistence = 't' AND relowner = "
                                "(SELECT oid FROM pg_roles WHERE rolname = :r)", r=rt.RUNTIME) == 0
    assert rt.live_worker_names() == [] and rt.DISPOSAL_REFUSED[rtenv.refused_at_start:] == []
    assert rt.JOIN_TIMEOUTS[rtenv.joins_at_start:] == []


def test_rt_zz_pooled_backend_hygiene_after_the_module(rtenv):
    if not rtenv.pooled:
        pytest.skip(f"{rt.POOLED_VAR}=1 is not set")
    assert rtenv.hygiene_before == {alias: [] for alias in rt.POOL_ALIASES}, rtenv.hygiene_before
    for alias, name in (("udyog_rt", "sweep_four"), ("udyog_rt_single", "sweep_single")):
        rows = poc.backend_hygiene_sweep(rtenv.runtimes[name], rt.POOL_ALIASES[alias])
        assert poc.hygiene_problems(rows, expected_search_path=rt.EXPECTED_SEARCH_PATH, expected_user=rt.RUNTIME,
                                    expected_backends=rt.POOL_ALIASES[alias]) == [], alias
    for name in rt.POOLED_NAMES:
        assert rtenv.runtimes[name].pool.checkedout() == 0, name
    with rt.console(rtenv.cfg) as show:
        pools = [p for p in show("SHOW POOLS") if p.get("database") in rt.POOL_ALIASES]
        servers = [s for s in show("SHOW SERVERS") if s.get("database") in rt.POOL_ALIASES]
    assert all(int(p["cl_waiting"]) == 0 and int(p["sv_active"]) == 0 for p in pools)
    assert {s["user"] for s in servers} <= {rt.RUNTIME}
    assert _admin_scalar(rtenv, _IDLE_IN_TX, d=rt.DATABASE) == 0
