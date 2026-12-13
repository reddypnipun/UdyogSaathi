"""Batch 5.3c.3b: LEGACY single-database SqlStore compatibility on real PostgreSQL. OWNER: Tarang.

OPT-IN against the disposable udyogsaathi-pg-legacy cluster only (api/tests/legacy_pg_env.py documents the variables,
password files, identity gates and database lifecycle). Every database-dependent test gets its own generated database
(lg_ + 16 hex, owned by udyog_legacy_app) and the PRODUCTION legacy path runs on it unchanged: SqlStore(url) ->
api.store_sql._make_engine -> check_schema -> create_all -> counter -> seed(); and, for L10, api.deps.get_store() with
DATABASE_URL set in-process to the validated URL.

Groups
  L0   target safety: bootstrap identity before any database exists; each database verified before and through the store
  L1   construction: exactly the legacy schema in `public` (catalogue), DDL recorded
  L2   seed equals the in-memory seed (api.deps._seeded_store), both markers
  L3   reopen + reseed: no DDL (statement recorder), only the counter upsert, data and decisions kept, ids continue
  L4   upgrade from a RECONSTRUCTED T2.3 layout (cb1e277): only the two later tables are added, history seeded once
  L5   NUMERIC exactness on PostgreSQL (replaces the SQLite-only text check and the `1E+2` representation case)
  L6   the store contract (test_store_contract, 42 functions), registered on the legacy PostgreSQL store
  L7   transactions and rollback (reused test_store_sql cases + one explicit no-open-transaction case)
  L8   schema validation: missing column, missing CHECK, another schema ignored; nothing changed, nothing left open
  L9   engine ownership/close and live engine settings
  L10  production activation (api.deps) on PostgreSQL: selection, one store under concurrency, restart, refusal
  L12  separation: the workspace constructor refuses a legacy PostgreSQL engine before connecting
  ZZ   audits: every generated database removed, nothing open, identity unchanged, no worker left
(L11, SQLite preservation, is the unchanged SQLite suites in the regular regression run.)
"""
from __future__ import annotations

import os
import re
import time
import types
from dataclasses import asdict
from decimal import Decimal as D

import pytest
from sqlalchemy import select, text, update

import api.deps
import api.store_sql as sq
from api.store_sql import SqlStore
from api.tests import legacy_pg_env as lg
from api.tests import rt_env as rt
from api.tests import test_store_contract as contract
from api.tests import test_store_sql as ssql
from api.tests import test_store_sql_insert_claim as claim
from api.tests import workspace_poc as poc
from agent.store import DELIVERY_FIELDS
from shared.models import ApprovalRequest, ApprovalStatus, Settings


def legacy_requested(env=os.environ) -> bool:
    """Collection-time switch only (non-empty). The fixture then validates strictly and FAILS on anything malformed."""
    return bool((env.get(lg.ENABLE_VAR) or "").strip())


pytestmark = pytest.mark.skipif(not legacy_requested(), reason="opt-in: needs TEST_LEGACY_PG_ENABLED=1 and the legacy "
                                                               "PostgreSQL environment (Batch 5.3c.3b)")
OWNER = "910000000099"  # the fake demo number the reused modules use


# ================================================================ environment and guards
@pytest.fixture(autouse=True, scope="module")
def _module_isolation():
    """FIRST fixture of this module (module scope, and `legacy` depends on it, so the order is explicit, not left to
    autouse ordering). 1) dotenv.load_dotenv is a no-op for the whole module (before configuration is loaded, before
    any test can import api.main; restored last). 2) The reused modules' raw threads become rt_env's RegisteredThread
    and test_store_sql's child processes become TrackedPopen. Everything is undone at module end, in reverse order."""
    with lg.dotenv_suppressed():
        mp = pytest.MonkeyPatch()
        try:
            for module in (contract, ssql, claim):
                mp.setattr(module, "threading", rt.registered_threading_namespace())
            mp.setattr(ssql, "subprocess", lg.tracked_subprocess_namespace())  # every child of a reused test is tracked
            yield
        finally:
            mp.undo()


@pytest.fixture(scope="module")
def legacy(_module_isolation):
    cfg = lg.load_config()  # UnsafeTarget (an error, not a skip) on anything malformed; same rule as every test check
    if cfg is None:
        pytest.skip(f"{lg.ENABLE_VAR} is not set")
    with lg.open_environment(cfg) as env:  # the bootstrap identity is verified before any database exists
        env.joins_at_start, env.killed_at_start = len(rt.JOIN_TIMEOUTS), len(lg.KILLED_CHILDREN)
        mp = pytest.MonkeyPatch()
        try:  # a reused test's child may start only with a clean environment and a tracked generated database URL
            mp.setattr(lg.TrackedPopen, "launch_check", staticmethod(
                lambda args, child_env: lg.child_launch_problems(args, child_env, cfg, env.tracker.records)))
            yield env
        finally:
            mp.undo()
    assert env.report is not None and env.report.status == "clean", f"cleanup report: {asdict(env.report)}"
    assert env.report.run_id == cfg.run_id


def _held_urls(legacy) -> list[str]:
    return [lg.app_url(legacy.cfg, name) for name in legacy.tracker.held]


@pytest.fixture(autouse=True)
def _guarded(legacy, monkeypatch):
    """Per test: no straggler before; every legacy engine opened during the test (SqlStore's own included) must be
    PostgreSQL on a TRACKED generated database of this cluster (or the L10 refusal target), so no reused fixture or
    reopen can silently reach SQLite or another database; afterwards no registered worker and no timed-out join."""
    stragglers, children = rt.live_worker_names(), lg.live_children()
    if stragglers or children:
        pytest.fail(f"refused to start: registered worker(s) {stragglers} or {len(children)} child process(es) from an "
                    "earlier test still running")
    forbidden = lg.forbidden_env_present(os.environ)  # strict before every test: nothing held is tolerated here
    if forbidden:
        pytest.fail(f"refused to start: forbidden variable(s) present {forbidden}")
    joins = len(rt.JOIN_TIMEOUTS)
    real = sq._make_engine

    def only_generated_postgresql(url):
        u = sq.normalise_url(url)
        if (u.get_backend_name() != "postgresql" or u.host != lg.HOST or u.port != lg.PORT
                or not (u.database in legacy.tracker.records or u.database == lg.DENIED_DB)):
            raise AssertionError("a legacy engine was requested outside this test's generated PostgreSQL databases")
        return real(url)
    monkeypatch.setattr(sq, "_make_engine", only_generated_postgresql)
    yield
    left, timed_out, children = rt.live_worker_names(), rt.JOIN_TIMEOUTS[joins:], lg.live_children()
    # After every function-scoped fixture of the test (deps_db included) has torn down. A HELD singleton's exact
    # validated URL is tolerated so its state is never undone under a live worker; the hold itself already failed the
    # test, and the next test's strict pre-check refuses to start while that URL is still set.
    forbidden = lg.forbidden_env_present(os.environ, held_database_urls=_held_urls(legacy))
    if left or timed_out or children or forbidden:
        pytest.fail(f"registered worker(s) still running after the test {left}; timed-out joins {timed_out}; "
                    f"{len(children)} child process(es) still running; forbidden variable(s) present {forbidden}")


@pytest.fixture
def lgdb(legacy):
    db = legacy.database()  # reserved -> created -> marked -> verified, or UnsafeTarget (state kept for the report)
    yield db
    if not legacy.tracker.drop(db.name):  # workers ended, stores closed, identity/owner/marker/sessions checked
        pytest.fail(f"generated database cleanup deferred: {legacy.tracker.records[db.name].reason}")


# -- the fixtures the reused modules expect, all on THIS test's generated database
@pytest.fixture
def url(lgdb):
    lgdb.verify()
    return lgdb.url


@pytest.fixture
def open_store(lgdb):
    return lgdb.open_store


@pytest.fixture
def store(lgdb, monkeypatch):
    monkeypatch.delenv("OWNER_PHONE", raising=False)
    s = lgdb.open_store(owner_phone="")
    s.seed()
    return s


@pytest.fixture
def owned(lgdb, monkeypatch):
    monkeypatch.setenv("OWNER_PHONE", contract.OWNER)
    s = lgdb.open_store(owner_phone=contract.OWNER)
    s.seed()
    return s


@pytest.fixture
def pg_like(lgdb):
    return lambda: lgdb.open_store(owner_phone=claim.OWNER)


# ================================================================ reused cases (registered under new names)
CONTRACT_EXCLUDED = {"test_inmemory_decide_approval_checks_and_changes_under_one_lock"}  # InMemoryStore only
SQL_EXCLUDED = {  # SQLite-only, or offline URL/DDL compilation that needs no server (they stay in their own module)
    "test_sqlite_keeps_decimals_as_text_not_floating_point",  # replaced by L5 (NUMERIC type and exact text)
    "test_database_urls_are_normalised", "test_a_bad_database_url_fails_loudly",
    "test_postgres_schema_compiles_with_exact_numeric_and_json",
    "test_postgres_conditional_decision_compiles_to_one_guarded_update", "test_postgres_schema_has_the_rate_checks",
}
DECIMAL_VALUES_EXCLUDED = ("1E+2",)  # NUMERIC has no positive exponent: replaced by L5
CLAIM_EXCLUDED: set = set()  # all seven, incl. the rowcount premise, which now runs on REAL psycopg


def _tests(module, excluded):
    names = sorted(n for n, f in vars(module).items() if n.startswith("test_") and callable(f))
    missing = sorted(set(excluded) - set(names))
    assert not missing, f"exclusions no longer exist: {missing}"
    return [n for n in names if n not in excluded]


def _clone(fn, name):
    g = types.FunctionType(fn.__code__, fn.__globals__, name, fn.__defaults__, fn.__closure__)
    g.__kwdefaults__, g.__qualname__, g.__module__, g.__doc__ = fn.__kwdefaults__, name, __name__, fn.__doc__
    for k, v in fn.__dict__.items():
        if k == "pytestmark":
            v = [pytest.mark.parametrize(m.args[0], [x for x in m.args[1] if x not in DECIMAL_VALUES_EXCLUDED],
                                         **m.kwargs).mark
                 if m.name == "parametrize" and m.args[0] == "value" else m for m in v]
        g.__dict__[k] = list(v) if isinstance(v, list) else v
    return g


REGISTERED: dict[str, tuple[str, str]] = {}
for _prefix, _module, _excluded in (("test_lg_contract__", contract, CONTRACT_EXCLUDED),
                                    ("test_lg_sql__", ssql, SQL_EXCLUDED),
                                    ("test_lg_claim__", claim, CLAIM_EXCLUDED)):
    for _n in _tests(_module, _excluded):
        _name = _prefix + _n[len("test_"):]
        assert _name not in globals(), _name
        globals()[_name] = _clone(getattr(_module, _n), _name)
        REGISTERED[_name] = (_module.__name__, _n)


# ================================================================ helpers
def _sessions(legacy, name: str) -> list[int]:
    return [r[0] for r in legacy.ops.rows("SELECT pid FROM pg_stat_activity WHERE datname = :n", n=name)]


def _wait_until(predicate, timeout=10.0) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def _pids(engine, n: int) -> set[int]:
    """n connections checked out together, so the pool holds (at least) n distinct server sessions afterwards."""
    conns = [engine.connect() for _ in range(n)]
    try:
        return {c.execute(text("SELECT pg_backend_pid()")).scalar_one() for c in conns}
    finally:
        for c in conns:
            c.close()


def _public_tables(engine) -> dict[str, int]:
    with engine.connect() as c:
        return dict(c.execute(text("SELECT c.relname::text, c.oid::bigint FROM pg_class c JOIN pg_namespace n ON "
                                   "n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', "
                                   "'i', 'S')")).all())


def _writes(statements: list[str]) -> list[str]:
    return [s for s in statements if re.match(r"\s*(INSERT|UPDATE|DELETE|MERGE)\b", s, re.I)]


def _created_tables(statements: list[str]) -> list[str]:
    return sorted(m.group(1) for s in lg.ddl(statements) if (m := re.match(r"\s*CREATE TABLE (\w+)", s)))


# ================================================================ L0: target safety
def test_lg_l0_the_bootstrap_identity_and_cluster_privileges_were_verified_first(legacy):
    assert lg.cluster_problems(legacy.cfg.instance, legacy.cluster) == []
    assert lg.cluster_problems(legacy.cfg.instance, legacy.ops.identity(), legacy.started) == []
    for db in (lg.BOOTSTRAP_DB, "postgres", "template1"):
        assert legacy.ops.scalar("SELECT has_database_privilege(:a, :d, 'CONNECT')", a=lg.APP, d=db) is False, db
    assert legacy.ops.rows("SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, rolcanlogin "
                           "FROM pg_roles WHERE rolname = :r", r=lg.APP) == [(False, False, False, False, False, True)]


def test_lg_l0_a_generated_database_is_verified_before_and_through_the_legacy_store(legacy, lgdb):
    assert legacy.tracker.records[lgdb.name].history == ["reserved", "created", "marked", "verified"]
    facts = legacy.ops.facts(lgdb.name)
    assert (facts.owner, facts.marker, facts.public_acl) == (lg.APP, lg.database_marker(legacy.cfg.instance,
                                                                                      lgdb.name), False)
    with lg.record_statements(lgdb.name) as statements:
        idn = lgdb.verify()  # short-lived production engine, disposed
    assert statements and lg.ddl(statements) == [] and _writes(statements) == []
    assert (idn.session_user, idn.database) == (lg.APP, lgdb.name)
    s = lgdb.open_store()
    assert lg.database_problems(legacy.cfg.instance, lgdb.name, lg.read_identity(s.engine), legacy.started) == []
    u = sq.normalise_url(s.url)
    assert u.password is None and set(dict(u.query)) == {"passfile", "require_auth"}


# ================================================================ L1-L4: construction, seed, reopen, upgrade
PG_TYPES = {"ExactDecimal": "numeric", "IsoDateTime": "text", "JSON": "json", "Boolean": "boolean", "Date": "date",
            "Text": "text", "BigInteger": "bigint", "Integer": "integer"}


def test_lg_l1_construction_creates_exactly_the_legacy_schema_in_public(lgdb):
    with lg.record_statements(lgdb.name) as statements:
        s = lgdb.open_store()
    assert _created_tables(statements) == sorted(sq.metadata.tables)
    assert all(re.match(r"\s*CREATE (TABLE|(UNIQUE )?INDEX)\b", x) for x in lg.ddl(statements))
    with s.engine.connect() as c:
        cols = {(t, n): (dt, prec, nul) for t, n, dt, prec, nul in c.execute(text(
            "SELECT table_name::text, column_name::text, data_type::text, numeric_precision, is_nullable::text "
            "FROM information_schema.columns WHERE table_schema = 'public'")).all()}
        elsewhere = c.execute(text("SELECT count(*) FROM information_schema.tables WHERE table_schema NOT IN "
                                   "('public', 'pg_catalog', 'information_schema')")).scalar()
        checks = {r[0] for r in c.execute(text(
            "SELECT con.conname::text FROM pg_constraint con JOIN pg_class t ON t.oid = con.conrelid JOIN pg_namespace "
            "n ON n.oid = t.relnamespace WHERE n.nspname = 'public' AND con.contype = 'c'"))}
        owners = {r[0] for r in c.execute(text("SELECT DISTINCT tableowner::text FROM pg_tables WHERE schemaname = "
                                               "'public'"))}
        counter = [tuple(r) for r in c.execute(select(sq.id_counter)).all()]
    assert {t for t, _n in cols} == set(sq.metadata.tables) and elsewhere == 0
    for table in sq.metadata.tables.values():
        for col in table.columns:
            dt, prec, nullable = cols[(table.name, col.name)]
            assert dt == PG_TYPES[type(col.type).__name__], (table.name, col.name, dt)
            assert prec is None or dt != "numeric", (table.name, col.name)  # unconstrained NUMERIC: every digit kept
            assert (nullable == "YES") == bool(col.nullable), (table.name, col.name)
        assert {c.name for c in table.columns} == {n for t, n in cols if t == table.name}
    assert checks == {"ck_rates_one_decision", "ck_freight_rates_one_decision"}
    assert owners == {lg.APP} and counter == [("ids", 0)]


def test_lg_l2_the_seed_equals_the_in_memory_seed_and_writes_both_markers(lgdb, monkeypatch):
    monkeypatch.delenv("OWNER_PHONE", raising=False)
    s = lgdb.open_store()
    s.seed()
    mem = api.deps._seeded_store()
    assert s.list_parties() == mem.list_parties()
    assert s.materials() == mem.materials()
    for m in mem.materials():
        assert s.rates_for(m, True, True) == mem.rates_for(m, True, True), m
    assert s.freight_rates(True, True) == mem.freight_rates(True, True)
    assert s.recipe_for("steel bracket") == mem.recipe_for("steel bracket")
    assert s.settings() == mem.settings() and s.price_history() == mem.price_history()
    with s.engine.connect() as c:
        keys = sorted(r[0] for r in c.execute(select(sq.meta.c.key)))
    assert keys == ["seed:steel_brackets.json", "seed_price_history:steel_brackets.json"]


def test_lg_l3_reopening_runs_no_ddl_keeps_every_record_and_reseeding_writes_nothing(lgdb):
    s = lgdb.open_store(owner_phone=OWNER)
    s.seed()
    rid = s.add_rate(ssql._rate(rate_per_kg_ex_gst=D("83.10")))
    assert s.decide_rate(rid, confirm=False) == "rejected"
    s.add_approval(ssql._approval("appr_keep"))
    decided = s.decide_approval("appr_keep", ApprovalStatus.approved, by="owner_dashboard")
    with s.engine.begin() as c:
        c.execute(update(sq.parties).where(sq.parties.c.id == "s_sharma").values(name="Sharma Steel (edited)"))
    last = s.new_id("run")
    tables, parties, history = _public_tables(s.engine), s.list_parties(), s.price_history()
    s.close()
    with lg.record_statements(lgdb.name) as statements:
        s2 = lgdb.open_store(owner_phone=OWNER)
        s2.seed()
        s2.seed()
    assert lg.ddl(statements) == []  # recorded: no CREATE/ALTER/DROP/... at all, not just unchanged OIDs
    writes = _writes(statements)
    assert writes and all(re.match(r"\s*INSERT INTO id_counter\b.*ON CONFLICT", w, re.S) for w in writes), writes
    assert _public_tables(s2.engine) == tables
    assert s2.list_parties() == parties and s2.get_party("s_sharma").name == "Sharma Steel (edited)"
    assert s2.get_rate(rid).rejected_by_owner is True and s2.get_approval("appr_keep") == decided
    assert s2.price_history() == history and s2.settings().owner_phone == OWNER
    assert int(s2.new_id("run").split("_")[1]) == int(last.split("_")[1]) + 1


HISTORICAL_T23_TABLES = sorted(set(sq.metadata.tables) - {"approval_deliveries", "price_history"})


def test_lg_l4_a_reconstructed_t23_layout_gains_only_the_later_tables_and_keeps_its_records(lgdb, monkeypatch):
    """RECONSTRUCTED historical layout (not a dump of a real historical database, and not a migration test): the 16
    tables of the T2.3 store (commit cb1e277), created from the CURRENT Table objects. The repository shows they are
    column-for-column identical: cb1e277's Settings model had the same 8 decimal fields that are columns today
    (price_move_threshold_pct, added with T3.3/T3.5 in a41e10c, lives in `meta` and is not a column);
    approval_deliveries arrived with T3.4 (0ff05ff) and price_history with T3.5 (a41e10c). Seeded as the T2.3 seed()
    did: the seed rows and the `seed:<file>` marker only. Then: owner activity of that era (an edited party, a
    rejected rate, an approved approval)."""
    monkeypatch.delenv("OWNER_PHONE", raising=False)
    e = lgdb.engine()
    old = SqlStore.__new__(SqlStore)  # only the connection-taking seed helpers; no engine, nothing of its own
    old._insert = sq.pg.insert
    seed = SqlStore._load_seed(sq.SEED)
    approval = ssql._approval("appr_t23", status=ApprovalStatus.approved, decided_at=ssql.T0, decided_by="owner")
    with e.begin() as c:
        for name in HISTORICAL_T23_TABLES:
            sq.metadata.tables[name].create(c)
        old._init_counter_in(c)
        for p in seed["parties"]:
            old._insert_ignore(c, sq.parties, sq._values(p), "id")
        for r in seed["recipes"]:
            old._insert_ignore(c, sq.recipes, sq._values(r), "product")
        old._insert_ignore(c, sq.settings_t, {"id": 1, **sq._values(seed["settings"], exclude=(
            "owner_phone", *sq.META_SETTINGS))}, "id")
        old._seed_rates(c, seed["rates"])
        old._seed_freight(c, seed["freight"])
        c.execute(sq.meta.insert().values(key=seed["marker"], value="2026-12-07T00:00:00"))
        c.execute(update(sq.parties).where(sq.parties.c.id == "s_sharma").values(name="Sharma Steel (edited)"))
        rejected = old._insert_rate(c, ssql._rate(rate_per_kg_ex_gst=D("83.10")))
        c.execute(sq.decide_statement(sq.rates, rejected, confirm=False))
        c.execute(sq.approvals.insert().values(**sq._values(approval, exclude=DELIVERY_FIELDS)))
    e.dispose()
    with lg.record_statements(lgdb.name) as statements:
        s = lgdb.open_store()
        s.seed()
    assert _created_tables(statements) == ["approval_deliveries", "price_history"]
    assert all(re.search(r"\b(approval_deliveries|price_history)\b", x) for x in lg.ddl(statements))
    assert s.get_party("s_sharma").name == "Sharma Steel (edited)" and len(s.list_parties()) == 9
    assert s.get_rate(rejected).rejected_by_owner is True and len(s.rates_for("MS angle", True, True)) == 5
    got = s.get_approval("appr_t23")
    assert got.status == ApprovalStatus.approved and got.decided_by == "owner" and got.delivery_status is None
    assert s.price_history() == api.deps._seeded_store().price_history() and s.price_history()
    assert s.settings().price_move_threshold_pct == Settings().price_move_threshold_pct  # absent key -> default
    with s.engine.connect() as c:
        keys = sorted(r[0] for r in c.execute(select(sq.meta.c.key)))
    assert keys == ["seed:steel_brackets.json", "seed_price_history:steel_brackets.json"]
    n = len(s.price_history())
    s.seed()
    assert len(s.price_history()) == n and int(s.new_id("x").split("_")[1]) > int(rejected.split("_")[1])


# ================================================================ L5: NUMERIC on PostgreSQL
@pytest.mark.parametrize("value, stored", [("1E+2", "100"),
                                           ("0.1000000000000000055511151231257827",
                                            "0.1000000000000000055511151231257827")])
def test_lg_l5_numeric_keeps_every_digit_and_normalises_only_a_positive_exponent(lgdb, value, stored):
    """Replaces two SQLite-specific assertions. (1) test_sqlite_keeps_decimals_as_text_not_floating_point: here the
    column is NUMERIC and the long value comes back digit for digit. (2) the reused exact-representation case for
    `1E+2`: PostgreSQL NUMERIC has no positive exponent (display scale >= 0), so the value is stored as 100 -
    numerically identical, a different Decimal tuple. The store's documented guarantee (every digit and the scale,
    "84.20 stays 84.20") is covered by the reused cases for every other value."""
    s = lgdb.open_store()
    rid = s.add_rate(ssql._rate(rate_per_kg_ex_gst=D(value)))
    got = s.get_rate(rid).rate_per_kg_ex_gst
    assert got == D(value) and str(got) == stored
    with s.engine.connect() as c:
        kind, txt = c.execute(text("SELECT pg_typeof(rate_per_kg_ex_gst)::text, rate_per_kg_ex_gst::text FROM rates "
                                   "WHERE id = :i"), {"i": rid}).one()
    assert (kind, txt) == ("numeric", stored)


# ================================================================ L7: transactions
def test_lg_l7_an_exception_inside_a_write_rolls_back_and_leaves_no_open_transaction(legacy, lgdb):
    s = lgdb.open_store()
    with pytest.raises(RuntimeError):
        with s._write() as c:
            c.execute(sq.meta.insert().values(key="lg_probe", value="never committed"))
            raise RuntimeError("abort mid-transaction")
    with s._read() as c:
        assert c.execute(select(sq.meta.c.key).where(sq.meta.c.key == "lg_probe")).first() is None
    assert s.engine.pool.checkedout() == 0
    assert legacy.ops.scalar("SELECT count(*) FROM pg_stat_activity WHERE datname = :n AND (xact_start IS NOT NULL "
                             "OR state LIKE 'idle in transaction%')", n=lgdb.name) == 0
    s.outbox_owner("after the rollback", "run_lg")
    assert s.owner_messages() == ["after the rollback"]


# ================================================================ L8: schema validation
def _refused_open(legacy, lgdb) -> str:
    before = _public_tables_now(legacy, lgdb)
    with pytest.raises(sq.SchemaMismatchError) as e:
        lgdb.open_store()
    assert _public_tables_now(legacy, lgdb) == before  # nothing created, altered or dropped
    assert _wait_until(lambda: _sessions(legacy, lgdb.name) == []), "the refused store left a connection open"
    msg = str(e.value)
    assert lgdb.url not in msg and legacy.cfg.passfile("app") not in msg and "passfile" not in msg
    assert "Nothing was changed" in msg and "Point DATABASE_URL at a new database" in msg  # the legacy message
    return msg


def _public_tables_now(legacy, lgdb):
    e = lgdb.engine()  # registered: closed before the drop
    try:
        return _public_tables(e)
    finally:
        e.dispose()


def test_lg_l8_an_older_layout_missing_a_column_is_refused_and_left_untouched(legacy, lgdb):
    e = lgdb.engine()
    with e.begin() as c:
        c.exec_driver_sql("CREATE TABLE rates (seq bigserial PRIMARY KEY, id text NOT NULL UNIQUE)")
    e.dispose()
    msg = _refused_open(legacy, lgdb)
    assert "table rates lacks columns" in msg and "material" in msg


def test_lg_l8_a_rates_table_without_its_one_decision_check_is_refused(legacy, lgdb):
    e = lgdb.engine()
    with e.begin() as c:
        sq.metadata.tables["rates"].create(c)
        c.exec_driver_sql("ALTER TABLE rates DROP CONSTRAINT ck_rates_one_decision")
    e.dispose()
    assert "table rates lacks CHECK ck_rates_one_decision" in _refused_open(legacy, lgdb)


def test_lg_l8_validation_reads_only_the_default_schema(lgdb):
    """check_schema(engine) with schema=None (every legacy caller): an incompatible `rates` in another schema of the same
    database neither blocks the open nor is touched."""
    e = lgdb.engine()
    with e.begin() as c:
        c.exec_driver_sql("CREATE SCHEMA lg_other")
        c.exec_driver_sql("CREATE TABLE lg_other.rates (id text)")
    s = lgdb.open_store()
    assert set(_public_tables(s.engine)) >= set(sq.metadata.tables)
    with s.engine.connect() as c:
        assert [r[0] for r in c.execute(text("SELECT column_name::text FROM information_schema.columns WHERE "
                                             "table_schema = 'lg_other' AND table_name = 'rates'"))] == ["id"]


# ================================================================ L9: ownership, close, engine settings
def test_lg_l9_close_releases_only_the_closed_stores_own_connections(legacy, lgdb):
    a, b = lgdb.open_store(), lgdb.open_store()
    mine, theirs = _pids(a.engine, 2), _pids(b.engine, 1)
    assert mine and theirs and not mine & theirs
    assert mine | theirs <= set(_sessions(legacy, lgdb.name))
    a.close()
    assert _wait_until(lambda: not mine & set(_sessions(legacy, lgdb.name))), "the closed store's sessions remain"
    assert theirs <= set(_sessions(legacy, lgdb.name))  # the other, deliberately open store is untouched
    assert len(b.list_parties()) == 0 and _pids(b.engine, 1) == theirs  # still working, on the same session


def test_lg_l9_the_legacy_engine_settings_and_ownership_are_unchanged(lgdb):
    s = lgdb.open_store()
    assert (s.workspace, s.schema, s._owns_engine, s.url) == (None, None, True, lgdb.url)
    assert sq.engine_role(s.engine) is None and (s.engine.dialect.name, s.engine.driver) == ("postgresql", "psycopg")
    assert s.engine.pool._pre_ping is True
    s.seed()
    for _ in range(10):
        s.rates_for("MS angle")
        s.list_parties()
    with s.engine.connect() as c:
        assert c.connection.driver_connection.prepare_threshold is None
        assert c.execute(text("SELECT count(*) FROM pg_prepared_statements")).scalar() == 0


# ================================================================ L10: production activation (api.deps)
@pytest.fixture
def deps_db(legacy, lgdb):
    """Only the validated URL is injected (in-process). A PRIVATE MonkeyPatch holds api.deps._store, DATABASE_URL,
    OWNER_PHONE and STORAGE_MODE, so nothing restores that state automatically: teardown goes through
    legacy_pg_env.release_singleton. Workers ended -> close_store() then restore (as before). A registered worker still
    alive after the bounded quiesce -> no close, no restore, the database is HELD (never dropped or swept; the
    MonkeyPatch and the singleton stay referenced for review) and the test fails, so the run cannot report clean."""
    lgdb.verify()
    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(api.deps, "_store", None)
        mp.setenv("DATABASE_URL", lgdb.url)
        mp.setenv("OWNER_PHONE", OWNER)
        mp.delenv("STORAGE_MODE", raising=False)
    except BaseException:
        mp.undo()
        raise
    yield lgdb
    if not lg.release_singleton(legacy.tracker, lgdb.name, api.deps.close_store, mp.undo,
                                keep=(mp, api.deps._store)):
        pytest.fail(f"api.deps singleton NOT released: {legacy.tracker.records[lgdb.name].reason}")


def _deps_store(legacy, db) -> SqlStore:
    s = api.deps.get_store()
    legacy.tracker.register(db.name, s)
    return s


def test_lg_l10_database_url_selects_a_seeded_legacy_store_with_the_configured_owner(legacy, deps_db):
    s = _deps_store(legacy, deps_db)
    assert type(s) is SqlStore and s.workspace is None and s.url == deps_db.url
    assert lg.database_problems(legacy.cfg.instance, deps_db.name, lg.read_identity(s.engine), legacy.started) == []
    assert s.settings().owner_phone == OWNER and len(s.list_parties()) == 9
    assert api.deps.get_store() is s


def test_lg_l10_concurrent_first_access_creates_one_store_and_seeds_once(legacy, deps_db):
    got = poc.bounded_race(6, lambda _i: api.deps.get_store(), timeout=60)
    assert all(x is got[0] for x in got)
    s = got[0]
    legacy.tracker.register(deps_db.name, s)
    assert len(s.list_parties()) == 9 and len(s.rates_for("MS angle", True, True)) == 4


def test_lg_l10_a_restart_keeps_every_record_releases_connections_and_never_reseeds(legacy, deps_db):
    s = _deps_store(legacy, deps_db)
    rid = s.add_rate(ssql._rate())
    assert s.decide_rate(rid, confirm=False) == "rejected"
    with s.engine.begin() as c:
        c.execute(update(sq.parties).where(sq.parties.c.id == "s_gupta").values(name="Gupta Metals (edited)"))
    pids = _pids(s.engine, 1)
    api.deps.close_store()
    assert _wait_until(lambda: not pids & set(_sessions(legacy, deps_db.name))), "close_store left sessions open"
    with lg.record_statements(deps_db.name) as statements:
        s2 = _deps_store(legacy, deps_db)
    assert s2 is not s and lg.ddl(statements) == []
    assert all(re.match(r"\s*INSERT INTO id_counter\b", w) for w in _writes(statements))  # no seed row written
    assert s2.get_party("s_gupta").name == "Gupta Metals (edited)" and s2.get_rate(rid).rejected_by_owner is True
    assert len(s2.list_parties()) == 9 and len(s2.rates_for("MS angle", True, True)) == 5


def test_lg_l10_a_database_the_role_may_not_use_fails_startup_with_no_fallback_or_leftovers(legacy):
    url = lg.app_url(legacy.cfg, lg.DENIED_DB, "app-denied")
    with pytest.MonkeyPatch.context() as mp:  # injected only for this block: restored BEFORE _guarded's post-check
        mp.setattr(api.deps, "_store", None)
        mp.setenv("DATABASE_URL", url)
        mp.setenv("OWNER_PHONE", OWNER)
        with pytest.raises(api.deps.StoreInitError) as e:
            api.deps.get_store()
        assert api.deps._store is None
    msg = str(e.value)
    assert "OperationalError" in msg and "No fallback" in msg
    assert url not in msg and legacy.cfg.passfile("app") not in msg and lg.APP not in msg
    assert e.value.__cause__ is None and e.value.__suppress_context__ is True
    assert os.environ.get("DATABASE_URL") == ""  # the conftest's value is back; the denied URL is gone
    assert legacy.ops.scalar("SELECT count(*) FROM pg_stat_activity WHERE usename = :u", u=lg.APP) == 0


# ================================================================ L12: separation from the workspace path
def test_lg_l12_the_workspace_constructor_refuses_a_legacy_postgresql_engine_before_connecting(lgdb):
    s = lgdb.open_store()
    with lg.record_statements(lgdb.name) as statements:
        with pytest.raises(sq.WrongEngineRole):
            SqlStore.for_workspace(s.engine, sq.WorkspaceSchema.generate())
    assert statements == []


# ================================================================ ZZ: audits (LAST)
def test_lg_zz_every_generated_database_is_gone_and_nothing_is_left_open(legacy):
    assert legacy.tracker.outstanding() == {} and legacy.tracker.close_failures == []
    assert legacy.ops.rows("SELECT datname::text FROM pg_database WHERE datname ~ '^lg_[0-9a-f]{16}$'") == []
    assert legacy.ops.scalar("SELECT count(*) FROM pg_stat_activity WHERE usename = :u", u=lg.APP) == 0
    assert legacy.ops.scalar("SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> "
                             "pg_backend_pid()") == 0
    assert lg.cluster_problems(legacy.cfg.instance, legacy.ops.identity(), legacy.started) == []
    assert rt.live_worker_names() == [] and rt.JOIN_TIMEOUTS[legacy.joins_at_start:] == []
    assert lg.live_children() == [] and lg.KILLED_CHILDREN[legacy.killed_at_start:] == []
    assert legacy.tracker.held == {}
    assert len(legacy.tracker.records) > 0 and all(r.state == "dropped" for r in legacy.tracker.records.values())
