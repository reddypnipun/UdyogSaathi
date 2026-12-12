"""Batch 5.2b: PgBouncer transaction-pooling compatibility, POSITIVE suite (B0, B1, B3-B6, B8, B9, reused 5.2a tests).
OWNER: Tarang.

OPT-IN. Skipped unless BOTH TEST_POSTGRES_URL (validated exactly as in 5.2a) and TEST_PGBOUNCER_ENABLED=1 are set. The
pooled and console targets are derived from the validated direct URL (port 56432; database = a fixed alias or the stats
console) and validated again before any connection. No other variable, file or provider is read; no network call
other than to the local PoC database and the local PgBouncer is made (FakeLLM, dry run, httpx blocked in P11).

Architecture under test: provisioning, DDL and schema inspection on the DIRECT admin engine; runtime traffic through
the transaction pooler. Session-state hazards (B2) and prepared-statement hazards (B7) live in
test_pgbouncer_negative_poc.py on their own alias, so negative controls never share a pool, engine or recorder with
this suite.

Pools: "four"  = alias udyog_poc (4 backends) through a client QueuePool;  "four_null" = the same alias, NullPool
       "single" = alias udyog_poc_single (1 backend), QueuePool;          "single_null" = the same alias, NullPool
"""
from __future__ import annotations

import os
import socket
import threading
import time
import types
from datetime import datetime

import psycopg
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError, ProgrammingError

import api.store_sql as sq
from api.tests import test_pg_workspace_poc as base
from api.tests import test_store_contract as contract
from api.tests import workspace_poc as poc

pytestmark = pytest.mark.skipif(
    not (os.environ.get(poc.ENV_VAR) or "").strip() or not poc.pgbouncer_enabled(),
    reason="opt-in PgBouncer experiment: needs TEST_POSTGRES_URL and TEST_PGBOUNCER_ENABLED=1 (Batch 5.2b)")

_QUEUE = {"pool_size": 5, "max_overflow": 10, "pool_timeout": 30}
_ONE = {"pool_size": 1, "max_overflow": 0, "pool_timeout": 20}
ENGINE_SPECS = {
    "four": ("udyog_poc", _QUEUE),
    "four_null": ("udyog_poc", {"nullpool": True}),
    "four_one_conn": ("udyog_poc", _ONE),
    "single": ("udyog_poc_single", _QUEUE),
    "single_null": ("udyog_poc_single", {"nullpool": True}),
    "single_one_conn": ("udyog_poc_single", _ONE),
}
ALIAS_OF = {name: alias for name, (alias, _kw) in ENGINE_SPECS.items()}
SWEEP_ENGINES = {"udyog_poc": "four", "udyog_poc_single": "single"}
HYGIENE_BEFORE: dict = {}


# ================================================================ fixtures
@pytest.fixture(scope="module")
def env():
    with poc.pooled_environment(ENGINE_SPECS) as e:
        # A4 (before): every backend of both positive pools, before any positive test runs
        for alias, name in SWEEP_ENGINES.items():
            with poc.sanitized_setup(f"hygiene sweep before the suite ({alias})"):
                rows = poc.backend_hygiene_sweep(e.engines[name], poc.ALIAS_POOL_SIZE[alias])
            HYGIENE_BEFORE[alias] = poc.hygiene_problems(rows, expected_search_path=e.expected_search_path,
                                                         expected_backends=poc.ALIAS_POOL_SIZE[alias])
        yield e
    assert not e.cleanup_failures, f"cleanup could not drop: {e.cleanup_failures}"


@pytest.fixture(autouse=True, scope="module")
def _reused_tests_use_the_bounded_registered_race():
    """The reused 5.2a tests call their module's race() (non-daemon threads, no check that every thread ended). Here it
    is routed to poc.bounded_race: same results and error check, plus a termination assertion and worker registration,
    so a timed-out thread can never be raced by cleanup. Undone after this module; the 5.2a module is unaffected."""
    mp = pytest.MonkeyPatch()
    mp.setattr(base, "race", lambda n, fn, timeout=60: poc.bounded_race(n, fn, timeout=timeout))
    yield
    mp.undo()


class PooledPG:
    """The `pg` object the reused 5.2a tests expect: .engine is the POOLED runtime engine, .tracker and provisioning
    are on the direct admin engine. No URL is exposed."""

    def __init__(self, env, name):
        self.env, self.pool = env, name
        self.engine = env.engines[name]
        self.admin, self.tracker, self.cp = env.admin, env.tracker, env.cp


@pytest.fixture
def pg(env, request):
    return PooledPG(env, getattr(request, "param", "four"))


@pytest.fixture
def make_ws(pg):
    """Provision on the DIRECT admin engine (the intended architecture); the returned real SqlStore runs on the pooled
    engine. Dropped on the admin engine at the end of the test."""
    made = []

    def make(*, seed=True, owner_phone="", engine=None):
        name = pg.tracker.new_schema()
        made.append(name)
        poc.provision_workspace(pg.admin, name, cp=pg.cp, workspace_id=f"wsid_{name}", seed=seed)
        return poc.WorkspaceSqlStore(engine or pg.engine, name, owner_phone=owner_phone)
    yield make
    for name in made:
        pg.tracker.drop_schema(name)
    with pg.admin.begin() as c:
        c.execute(pg.cp.workspaces.delete().where(pg.cp.workspaces.c.schema_name.in_(made)))


def _with_bystander(pg, make_ws, owner_phone):
    store, bystander = make_ws(owner_phone=owner_phone), make_ws()
    return store, bystander, poc.snapshot(pg.engine, bystander.schema)


@pytest.fixture
def store(pg, make_ws, monkeypatch):
    monkeypatch.delenv("OWNER_PHONE", raising=False)
    s, bystander, before = _with_bystander(pg, make_ws, "")
    yield s
    assert poc.snapshot(pg.engine, bystander.schema) == before, "the bystander workspace changed"


@pytest.fixture
def owned(pg, make_ws, monkeypatch):
    monkeypatch.setenv("OWNER_PHONE", base.OWNER)
    s, bystander, before = _with_bystander(pg, make_ws, base.OWNER)
    yield s
    assert poc.snapshot(pg.engine, bystander.schema) == before, "the bystander workspace changed"


@pytest.fixture
def one_conn_engine(env):
    """For the reused 5.2a P4 tests: ONE client connection (QueuePool 1/0) to the ONE-backend alias, so their unchanged
    'same backend pid' assertions are meaningful through the pooler."""
    return env.engines["single_one_conn"]


# ================================================================ reuse without misleading collection
def _clone(fn, name):
    """A copy of a test function under a new name (same code, globals and marks), so marks added here never touch the
    original object collected by its own module."""
    g = types.FunctionType(fn.__code__, fn.__globals__, name, fn.__defaults__, fn.__closure__)
    g.__kwdefaults__, g.__qualname__, g.__module__, g.__doc__ = fn.__kwdefaults__, name, __name__, fn.__doc__
    for k, v in fn.__dict__.items():
        g.__dict__[k] = list(v) if isinstance(v, list) else v
    return g


REGISTERED: dict[str, str] = {}


def _register(name, fn, pools=None):
    assert name.startswith("test_pooled") and name not in globals(), name
    g = _clone(fn, name)
    if pools:
        g = pytest.mark.parametrize("pg", pools, indirect=True)(g)
    globals()[name] = g
    REGISTERED[name] = fn.__name__


# A2: the 50 store-contract cases (same selection as 5.2a P1) on the four-backend pool, bystander snapshot kept
for _n in base.P1_CONTRACT_TESTS:
    _register("test_pooled_contract__" + _n[len("test_"):], getattr(contract, _n))
P1_EXTRAS = ("test_p1_list_enquiries_materials_and_price_history", "test_p1_record_delivery_state_machine",
             "test_p1_save_settings_and_results_is_compare_and_set", "test_p1_seed_again_changes_nothing")
for _n in P1_EXTRAS:
    _register("test_pooled_contract_extra__" + _n[len("test_"):], getattr(base, _n))

# A3 + B8: P2, P3, P9, P10, P11 unchanged, through the 4-backend pool, the 1-backend pool, and NullPool
ISOLATION_POOLS = ["four", "single", "four_null"]
ISOLATION_TESTS = ("test_p2_identical_ids_hold_independent_records",
                   "test_p3_approval_decisions_have_one_winner_per_workspace",
                   "test_p3_delivery_claims_have_one_winner_per_workspace",
                   "test_p3_rate_decisions_have_one_winner_per_workspace",
                   "test_p3_settings_compare_and_set_and_ids_are_independent_per_workspace",
                   "test_p9_control_statements_keep_their_schema_on_a_workspace_mapped_connection",
                   "test_p9_workspaces_are_selected_only_through_validated_control_rows",
                   "test_p10_request_context_selects_the_real_workspace_store_under_concurrency",
                   "test_p11_concurrent_agent_runs_stay_in_their_own_workspace")
for _n in ISOLATION_TESTS:
    _register("test_pooled__" + _n[len("test_"):], getattr(base, _n), pools=ISOLATION_POOLS)

# P4 unchanged: one client connection on the one-backend alias (backend-pid assertions hold there by construction)
P4_TESTS = ("test_p4_alternating_workspaces_reuse_one_connection_without_leaking",
            "test_p4_rollbacks_and_errors_leave_the_next_workspace_operation_clean",
            "test_p4_contention_on_one_connection_serialises_without_crossing")
for _n in P4_TESTS:
    _register("test_pooled__" + _n[len("test_"):], getattr(base, _n))

# P8 seeding is runtime DML (the store's own seed()): through the pooler
P8_RUNTIME = ("test_p8_seed_markers_and_counters_are_independent_and_reseeding_is_a_no_op",
              "test_p8_concurrent_seeding_of_one_unseeded_workspace_seeds_once")
for _n in P8_RUNTIME:
    _register("test_pooled__" + _n[len("test_"):], getattr(base, _n))

# A7 experiment (recorded, not the intended architecture): DDL, inspection and provisioning THROUGH the pooler
DDL_EXPERIMENT = ("test_p6_explicit_inspection_flags_only_the_broken_workspace",
                  "test_p6_an_empty_schema_passes_and_a_bad_name_is_refused_before_inspection",
                  "test_p6_finding_production_check_schema_does_not_see_a_mapped_workspace",
                  "test_p7_successful_provisioning_is_complete",
                  "test_p7_a_failure_anywhere_leaves_no_schema_no_tables_and_no_control_row",
                  "test_p8_concurrent_provisioning_of_one_name_has_one_winner_and_leaves_one_complete_workspace",
                  "test_p8_concurrent_provisioning_of_different_workspaces_all_succeed")
for _n in DDL_EXPERIMENT:
    _register("test_pooled_ddl_experiment__" + _n[len("test_"):], getattr(base, _n))

EXPECTED_REUSED = (len(base.P1_CONTRACT_TESTS) + len(P1_EXTRAS) + len(ISOLATION_TESTS) + len(P4_TESTS)
                   + len(P8_RUNTIME) + len(DDL_EXPERIMENT))


def test_pooled_b0_reuse_registry_is_exact_and_nothing_is_collected_twice():
    assert len(base.P1_CONTRACT_TESTS) >= 40
    assert len(REGISTERED) == EXPECTED_REUSED
    assert all(n in globals() for n in REGISTERED)
    # no 5.2a or contract test name is collected again from this module
    assert not [n for n in globals() if n.startswith("test_") and not n.startswith("test_pooled")]
    # direct-only 5.2a tests are not reused (backend pid on a 4-backend pool, login-role P5, P13 measurements)
    assert not {"test_p5_a_restricted_role_with_an_empty_search_path_fails_closed",
                "test_p13_provisioning_scalability"} & set(REGISTERED.values())
    # the originals keep their own marks: cloning never mutated them
    assert not any(m.name == "parametrize" and m.args and m.args[0] == "pg"
                   for n in ISOLATION_TESTS for m in getattr(getattr(base, n), "pytestmark", []))


# ================================================================ B0: targets, configuration, pooling behaviour
def test_pooled_b0_2_every_alias_reached_the_verified_direct_database(env):
    assert set(env.identity) == set(poc.POOLED_ALIASES)
    for alias, (db, user, _start, seen) in env.identity.items():
        assert (db, user, seen) == (poc.ALLOWED_DATABASE, poc.ALLOWED_BOOTSTRAP_USER, True), alias


def test_pooled_b0_3_effective_configuration_through_the_stats_only_console(env):
    with poc.console(env.console_url) as show:
        version = " ".join(str(v) for r in show("SHOW VERSION") for v in r.values())
        cfg = poc.config_map(show("SHOW CONFIG"))
        dbs = {r["name"]: r for r in show("SHOW DATABASES")}
    assert poc.PGBOUNCER_VERSION in version, "unexpected PgBouncer version"
    # admin access is verified as DISABLED from the effective configuration (admin_users empty) and the console is used
    # only through the read-only SHOW allowlist; no admin-capable command is ever sent.
    expected = {"pool_mode": "transaction", "max_prepared_statements": "0", "reserve_pool_size": "0",
                "server_reset_query": "", "server_reset_query_always": "0", "admin_users": "",
                "stats_users": poc.ALLOWED_BOOTSTRAP_USER, "default_pool_size": "4", "min_pool_size": "0",
                "auth_type": "scram-sha-256", "listen_port": "6432", "query_wait_timeout": "30"}
    got = {k: cfg.get(k) for k in expected}
    assert got == expected
    assert poc.ALLOWED_BOOTSTRAP_USER not in [u.strip() for u in cfg.get("admin_users", "").split(",")]
    assert all(rows for rows in (version, cfg, dbs)), "the stats user could not read the console"
    assert set(dbs) == set(poc.POOLED_ALIASES) | {poc.CONSOLE_DATABASE}  # no wildcard or extra databases
    for alias in poc.POOLED_ALIASES:
        d = dbs[alias]
        reserve_key = "reserve_pool_size" if "reserve_pool_size" in d else "reserve_pool"
        assert (d["host"], int(d["port"]), d["database"], int(d["pool_size"]), int(d[reserve_key]),
                d["pool_mode"]) == (poc.UPSTREAM_HOST, poc.UPSTREAM_PORT, poc.ALLOWED_DATABASE,
                                    poc.ALIAS_POOL_SIZE[alias], 0, "transaction"), alias
    print(f"\nB0.3 PgBouncer {poc.PGBOUNCER_VERSION}; track_extra_parameters={cfg.get('track_extra_parameters')!r}")


def test_pooled_b0_4_deterministic_backend_reassignment(env):
    """C1 holds p1; H2-H4 hold the other three backends; C1 commits; H5 MUST receive p1 (the only idle backend of a
    pool at its cap of 4). Then H2 commits and C1's next transaction MUST receive H2's backend."""
    eng = env.engines["four_null"]  # every connect() is a distinct client connection to PgBouncer
    pid_sql = select(func.pg_backend_pid())
    conns = []
    try:
        def hold():
            c = eng.connect()
            conns.append(c)
            c.begin()
            return c, c.execute(pid_sql).scalar_one()
        c1, p1 = hold()
        h2, p2 = hold()
        _h3, p3 = hold()
        _h4, p4 = hold()
        assert len({p1, p2, p3, p4}) == 4, "four overlapping transactions must use four distinct backends"
        with poc.console(env.console_url) as show:
            assert sorted(poc.server_pids(show, "udyog_poc")) == sorted({p1, p2, p3, p4})
        c1.commit()
        _h5, p5 = hold()
        assert p5 == p1, "the only idle backend was not the one handed to the next client"
        h2.commit()
        c1.begin()
        assert c1.execute(pid_sql).scalar_one() == p2, "C1's next transaction did not get the released backend"
        assert p2 != p1
    finally:
        for c in conns:
            c.close()


def test_pooled_b0_4_pool_cap_four_backends_and_waiting_clients(env):
    eng = env.engines["four_null"]
    pid_sql = select(func.pg_backend_pid())
    holders, held = [], []
    try:
        for _ in range(4):
            c = eng.connect()
            holders.append(c)
            c.begin()
            held.append(c.execute(pid_sql).scalar_one())
        assert len(set(held)) == 4

        def waiter(_i):
            with eng.connect() as c:
                with c.begin():
                    return c.execute(pid_sql).scalar_one()
        result: dict = {}
        t = poc.start_worker(lambda: result.update(pids=poc.bounded_race(2, waiter, timeout=40)), name="poc-b0-cap")
        with poc.console(env.console_url) as show:
            assert poc.wait_until(lambda: poc.cl_waiting(show, "udyog_poc") == 2, 15), "two clients were not queued"
            assert len(poc.server_pids(show, "udyog_poc")) == 4, "the pool exceeded its cap"
        for c in holders:
            c.commit()
        t.join(45)
        assert not t.is_alive(), "the waiting clients did not finish"
        assert set(result["pids"]) <= set(held)
    finally:
        for c in holders:
            c.close()


def test_pooled_b0_5_every_runtime_connection_has_prepare_threshold_none_and_autocommit_off(env):
    for name in ENGINE_SPECS:
        with env.engines[name].connect() as c:
            raw = c.connection.dbapi_connection
            assert env.driver_audit.check(raw) == [], name
            assert raw.prepare_threshold is None and raw.autocommit is False
    assert env.driver_audit.checked > 0 and env.driver_audit.violations == []


def test_pooled_b1_backend_hygiene_before_the_positive_suite(env):
    assert HYGIENE_BEFORE == {alias: [] for alias in SWEEP_ENGINES}


# ================================================================ B3 / P4 through the pooler
def test_pooled_b3_one_backend_alternates_workspaces_across_distinct_client_connections(env, make_ws):
    eng = env.engines["single_null"]
    a, b = make_ws(engine=eng), make_ws(engine=eng)
    pids = set()
    for i in range(30):
        s = (a, b)[i % 2]
        s.outbox_owner(f"{s.schema}-{i}", "run_b3")
        pids.add(base.backend_pid(s))
    assert len(pids) == 1  # different client connections, one server backend, both workspaces
    assert a.owner_messages(100) == [f"{a.schema}-{i}" for i in range(0, 30, 2)]
    assert b.owner_messages(100) == [f"{b.schema}-{i}" for i in range(1, 30, 2)]
    with eng.connect() as c:
        assert "schema_translate_map" not in c.get_execution_options()
        assert c.execute(text("SHOW search_path")).scalar_one() == env.expected_search_path
        with pytest.raises(ProgrammingError) as e:
            c.execute(select(sq.meta))
        assert isinstance(e.value.orig, psycopg.errors.UndefinedTable)


@pytest.mark.parametrize("engine_name", ["four_one_conn", "four_null"])
def test_pooled_p4_four_backends_alternation_rollbacks_and_errors_stay_correct(env, make_ws, engine_name):
    """Transaction pooling may hand each transaction a different backend; correctness must not depend on which."""
    eng = env.engines[engine_name]
    a, b = make_ws(engine=eng), make_ws(engine=eng)
    pids = set()
    for i in range(40):
        s = (a, b)[i % 2]
        s.outbox_owner(f"{s.schema}-{i}", "run_p4")
        pids.add(base.backend_pid(s))
    assert 1 <= len(pids) <= 4
    assert a.owner_messages(100) == [f"{a.schema}-{i}" for i in range(0, 40, 2)]
    assert b.owner_messages(100) == [f"{b.schema}-{i}" for i in range(1, 40, 2)]
    with pytest.raises(base.Boom):
        with a._write() as c:
            c.execute(sq.owner_outbox.insert().values(text="rolled back", run_id=None, created_at=datetime.now()))
            raise base.Boom()
    b.outbox_owner("b after a's rollback", "run_p4")
    assert "rolled back" not in a.owner_messages(100) and b.owner_messages(100)[-1] == "b after a's rollback"
    with pytest.raises(DBAPIError):
        with a._read() as c:
            c.execute(text("SELECT 1/0"))
    assert b.get_party("s_sharma").name == "Sharma Steel"
    a.add_approval(base.approval("appr_p4"))
    with pytest.raises(ValueError):
        a.add_approval(base.approval("appr_p4", preview="changed"))
    assert b.add_approval(base.approval("appr_p4", preview="B's own")) == "appr_p4"
    assert (a.get_approval("appr_p4").preview_text, b.get_approval("appr_p4").preview_text) == \
        ("Namaste ji, PoC", "B's own")
    if engine_name == "four_one_conn":
        assert eng.pool.checkedout() == 0
    with eng.connect() as c:
        assert "schema_translate_map" not in c.get_execution_options()
        assert c.execute(text("SHOW search_path")).scalar_one() == env.expected_search_path


# ================================================================ P5 through the pooler (transaction-scoped only)
def test_pooled_p5_set_local_role_and_local_empty_search_path_fail_closed_and_do_not_survive(pg, make_ws):
    a, b = make_ws(), make_ws()
    role, _password = pg.tracker.create_runtime_role([a.schema, b.schema])
    del _password  # never used or printed: the role is entered with SET LOCAL ROLE, not a login
    q = poc.quote_ident(poc.checked_role(role))
    eng = pg.engine

    def restricted(work, schema=None):
        with eng.connect() as c:
            if schema:
                c.execution_options(schema_translate_map=poc.translate_map(schema))
            with c.begin():
                c.execute(text(f"SET LOCAL ROLE {q}"))
                c.execute(text("SELECT set_config('search_path', '', true)"))
                assert tuple(c.execute(text("SELECT current_user::text, current_setting('search_path')")).one()) \
                    == (role, "")
                return work(c)
    try:
        for stmt in (select(sq.parties), select(sq.meta), select(sq.approvals)):
            with pytest.raises(ProgrammingError) as e:
                restricted(lambda c, s=stmt: c.execute(s).all())
            assert isinstance(e.value.orig, psycopg.errors.UndefinedTable)
        assert len(restricted(lambda c: c.execute(select(sq.parties)).all(), a.schema)) == 9
        assert restricted(lambda c: c.execute(select(sq.parties)).all(), b.schema)  # shared role: not tenant auth
        pg.tracker.revoke_schema(role, b.schema)
        with pytest.raises(ProgrammingError) as e:
            restricted(lambda c: c.execute(select(sq.parties)).all(), b.schema)
        assert isinstance(e.value.orig, psycopg.errors.InsufficientPrivilege)
        # nothing survives the transaction, on any backend of the pool
        rows = poc.backend_hygiene_sweep(pg.engine, poc.ALIAS_POOL_SIZE["udyog_poc"])
        assert poc.hygiene_problems(rows, expected_search_path=pg.env.expected_search_path,
                                    expected_backends=poc.ALIAS_POOL_SIZE["udyog_poc"]) == []
    finally:
        pg.tracker.drop_role(role)


# ================================================================ A7: the intended provisioning path
def test_pooled_a7_admin_provisioning_serves_pooled_runtime_and_rolls_back_cleanly(pg):
    name = pg.tracker.new_schema()
    wid = f"wsid_{name}"
    try:
        poc.provision_workspace(pg.admin, name, cp=pg.cp, workspace_id=wid)
        poc.check_schema_in(pg.admin, name)
        s = poc.WorkspaceSqlStore(pg.engine, name)
        assert len(s.list_parties()) == 9 and s.new_id("run") == "run_7"
        assert poc.control_plane_resolver(pg.engine, pg.cp)(wid).schema == name
        failed = pg.tracker.new_schema()
        with pytest.raises(poc.InjectedFailure):
            poc.provision_workspace(pg.admin, failed, cp=pg.cp, workspace_id=f"wsid_{failed}", fail_at="after_seed")
        assert not poc.schema_exists(pg.admin, failed)
        with pytest.raises(poc.UnknownWorkspace):
            poc.control_plane_resolver(pg.engine, pg.cp)(f"wsid_{failed}")
        pg.tracker.drop_schema(failed)
    finally:
        pg.tracker.drop_schema(name)
        with pg.admin.begin() as c:
            c.execute(pg.cp.workspaces.delete().where(pg.cp.workspaces.c.id == wid))


# ================================================================ B4, B9: concurrency and queueing
def test_pooled_b4_sixteen_threads_on_four_backends_keep_both_workspaces_correct(env, make_ws):
    a, b = make_ws(), make_ws()
    stores = (a, b)

    def go(i):
        s, pids = stores[i % 2], set()
        for k in range(10):
            s.outbox_owner(f"{s.schema}:{i}:{k}", "run_b4")
            pids.add(base.backend_pid(s))
        return pids
    out = poc.bounded_race(16, go, timeout=120)
    assert 1 <= len(set().union(*out)) <= 4
    for which, s in enumerate(stores):
        msgs = s.owner_messages(1000)
        assert len(msgs) == 80
        assert set(msgs) == {f"{s.schema}:{i}:{k}" for i in range(which, 16, 2) for k in range(10)}
    with poc.console(env.console_url) as show:
        assert len(poc.server_pids(show, "udyog_poc")) <= 4


def test_pooled_b9_clients_beyond_the_single_backend_queue_and_all_complete(env):
    eng, hold = env.engines["single_null"], 0.5
    stop, seen = threading.Event(), {"max_waiting": 0}

    def sampler():
        with poc.console(env.console_url) as show:
            while not stop.is_set():
                seen["max_waiting"] = max(seen["max_waiting"], poc.cl_waiting(show, "udyog_poc_single"))
                stop.wait(0.05)

    def go(_i):
        with eng.connect() as c:
            with c.begin():
                pid = c.execute(select(func.pg_backend_pid())).scalar_one()
                time.sleep(hold)
                return pid
    st = poc.start_worker(sampler, name="poc-b9-sampler")
    t0 = time.monotonic()
    try:
        pids = poc.bounded_race(3, go, timeout=60)
    finally:
        stop.set()
        st.join(10)
    elapsed = time.monotonic() - t0
    assert not st.is_alive()
    assert len(set(pids)) == 1 and elapsed >= 3 * hold * 0.9
    assert seen["max_waiting"] >= 1, "no client was ever observed waiting for the single backend"


# ================================================================ B5: backend termination mid-transaction
def _direct_count(admin, schema, token):
    with admin.connect() as c:
        return c.execute(text(f"SELECT count(*) FROM {poc.quote_ident(poc.checked_workspace_schema(schema))}"
                              ".owner_outbox WHERE text = :t"), {"t": token}).scalar_one()


def test_pooled_b5_terminating_the_backend_mid_transaction_commits_nothing_and_the_pool_recovers(env, make_ws):
    a, b = make_ws(), make_ws()
    token = "b5-" + os.urandom(8).hex()
    ready, go_on, info = threading.Event(), threading.Event(), {}

    def worker():
        try:
            with a._write() as c:  # a real store transaction on the pooled engine
                c.execute(text("SELECT set_config('application_name', :t, true)"), {"t": token})
                c.execute(sq.owner_outbox.insert().values(text=token, run_id="run_b5", created_at=datetime.now()))
                info["pid"] = c.execute(select(func.pg_backend_pid())).scalar_one()
                ready.set()
                if not go_on.wait(30):
                    raise TimeoutError("coordinator did not signal")
                c.execute(text("SELECT 1"))  # the backend is gone: must fail
                info["after"] = "no error"
        except BaseException as e:  # noqa: BLE001
            info["error"] = e
    t = poc.start_worker(worker, name="poc-b5")
    try:
        assert ready.wait(30), "the worker never opened its transaction"
        pid = info["pid"]

        def owned_and_open():
            act = poc.backend_activity(env.admin, pid) or {}
            return (act.get("state"), bool(act.get("has_xid")), act.get("application_name")) == \
                ("idle in transaction", True, token)
        assert poc.wait_until(owned_and_open, 10), "the backend is not visibly holding the tagged open transaction"
        poc.terminate_verified_backend(env.admin, env.console_url, pid, alias="udyog_poc",
                                       states=frozenset({"idle in transaction"}), application_name=token,
                                       require_xid=True)
    finally:
        go_on.set()
        t.join(30)
    assert not t.is_alive(), "the worker thread did not terminate"
    assert "after" not in info, "a statement succeeded on a terminated backend"
    err = info.get("error")
    assert isinstance(err, DBAPIError) and isinstance(err.orig, psycopg.OperationalError), \
        poc.safe_error(err) if err else "no error"
    assert _direct_count(env.admin, a.schema, token) == 0 and _direct_count(env.admin, b.schema, token) == 0
    assert token not in a.owner_messages(100) + b.owner_messages(100)
    with poc.console(env.console_url) as show:
        assert poc.wait_until(lambda: pid not in poc.server_pids(show, "udyog_poc"), 15)
    a.outbox_owner("a after b5", "run_b5")
    b.outbox_owner("b after b5", "run_b5")
    assert a.owner_messages(100) == ["a after b5"] and b.owner_messages(100) == ["b after b5"]


# ================================================================ B6: three different ways a client can go away
def _token_backends(admin, token):
    with admin.connect() as c:
        return [dict(r) for r in c.execute(text("SELECT pid, state FROM pg_stat_activity WHERE application_name = :t"),
                                           {"t": token}).mappings()]


def _no_open_transaction_for(admin, token):
    return not any((r["state"] or "").startswith("idle in transaction") for r in _token_backends(admin, token))


def test_pooled_b6a_rollback_on_close_discards_the_uncommitted_write(env, make_ws):
    """(a) Normal close: SQLAlchemy issues ROLLBACK on close. This proves only that path."""
    a, b = make_ws(), make_ws()
    token = "b6a-" + os.urandom(8).hex()
    c = env.engines["four"].connect()
    try:
        c.execution_options(schema_translate_map=poc.translate_map(a.schema))
        c.begin()
        c.execute(text("SELECT set_config('application_name', :t, true)"), {"t": token})
        c.execute(sq.owner_outbox.insert().values(text=token, run_id="run_b6", created_at=datetime.now()))
        assert _direct_count(env.admin, a.schema, token) == 0  # not visible outside its transaction
    finally:
        c.close()
    assert poc.wait_until(lambda: _no_open_transaction_for(env.admin, token), 10)
    assert _direct_count(env.admin, a.schema, token) == 0 and token not in a.owner_messages(100)
    a.outbox_owner("a after b6a", "r")
    b.outbox_owner("b after b6a", "r")
    assert a.owner_messages() == ["a after b6a"] and b.owner_messages() == ["b after b6a"]


def _raw_uncommitted_write(env, schema, token):
    conn = poc.raw_pooled_connection(env.pooled("udyog_poc"))
    with conn.cursor() as cur:
        cur.execute("SELECT set_config('application_name', %s, true)", (token,))
        cur.execute(f"INSERT INTO {poc.quote_ident(poc.checked_workspace_schema(schema))}.owner_outbox "
                    "(text, run_id, created_at) VALUES (%s, %s, %s)", (token, "run_b6", datetime.now().isoformat()))
        cur.execute("SELECT pg_backend_pid()")
        pid = cur.fetchone()[0]
    assert poc.wait_until(lambda: (poc.backend_activity(env.admin, pid) or {}).get("state") == "idle in transaction",
                          10)
    return conn, pid


def _after_disconnect(env, a, b, token, pid, label):
    assert poc.wait_until(lambda: _no_open_transaction_for(env.admin, token), 15), \
        f"{label}: a backend kept the dead client's transaction open"
    assert _direct_count(env.admin, a.schema, token) == 0 and _direct_count(env.admin, b.schema, token) == 0
    kept = poc.backend_activity(env.admin, pid) is not None
    print(f"\n{label}: server backend {'kept by PgBouncer (rolled back)' if kept else 'closed'}")
    a.outbox_owner(f"a after {label}", "r")
    b.outbox_owner(f"b after {label}", "r")
    assert a.owner_messages() == [f"a after {label}"] and b.owner_messages() == [f"b after {label}"]


def test_pooled_b6b_protocol_termination_without_rollback_commits_nothing(env, make_ws):
    """(b) The client sends the protocol Terminate message and closes (libpq PQfinish), with NO ROLLBACK."""
    a, b = make_ws(), make_ws()
    token = "b6b-" + os.urandom(8).hex()
    conn, pid = _raw_uncommitted_write(env, a.schema, token)
    try:
        conn.pgconn.finish()
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - already finished
            pass
    _after_disconnect(env, a, b, token, pid, "B6b protocol termination")


def test_pooled_b6c_abrupt_client_socket_shutdown_commits_nothing(env, make_ws):
    """(c) SIMULATED abrupt client loss: the client's TCP socket is shut down with no Terminate message and no
    ROLLBACK. This is NOT a network partition, a half-open connection or a PgBouncer/PostgreSQL crash."""
    a, b = make_ws(), make_ws()
    token = "b6c-" + os.urandom(8).hex()
    conn, pid = _raw_uncommitted_write(env, a.schema, token)
    s = socket.socket(fileno=conn.pgconn.socket)
    try:
        s.shutdown(socket.SHUT_RDWR)
    finally:
        s.detach()  # libpq still owns the descriptor
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - the socket is already shut down
            pass
    _after_disconnect(env, a, b, token, pid, "B6c abrupt socket shutdown")


# ================================================================ B1 (after) + audits: keep this the LAST test
def test_pooled_zz_b1_statement_audit_driver_audit_and_backend_hygiene_after_the_suite(env):
    assert env.recorder.count > 0
    assert env.recorder.violations == [], env.recorder.violations
    assert env.driver_audit.checked > 0 and env.driver_audit.violations == []
    for alias, name in SWEEP_ENGINES.items():
        rows = poc.backend_hygiene_sweep(env.engines[name], poc.ALIAS_POOL_SIZE[alias])
        assert poc.hygiene_problems(rows, expected_search_path=env.expected_search_path,
                                    expected_backends=poc.ALIAS_POOL_SIZE[alias]) == [], alias
    print(f"\nB1 statements audited: {env.recorder.count}; DBAPI connections checked: {env.driver_audit.checked}")
