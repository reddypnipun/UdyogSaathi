"""Batch 5.3a: production workspace storage against a REAL database. OWNER: Tarang.

OPT-IN, exactly like the 5.2 suites:
  * TEST_POSTGRES_URL (validated by the 5.2 rules before any connection: 127.0.0.1/localhost, port 55432, database
    udyog_poc, user udyog_poc, no query parameters) enables the DIRECT target;
  * TEST_PGBOUNCER_ENABLED=1 additionally enables the POOLED targets (the 5.2b PgBouncer aliases, identity-verified
    against the direct database before any pooled write).
Nothing else is read: never DATABASE_URL, .env or any provider.

System under test: the PRODUCTION code only -- SqlStore.for_workspace, api.workspace_storage.make_runtime_engine /
make_admin_engine / SharedEngines / provision_workspace_schema / verify_runtime_restrictions. The 5.2 helpers in
workspace_poc are used only as test SAFETY machinery (target validation, preflight, tracked cleanup, identity probes,
statement audit, hygiene sweep, bounded races) and for snapshots on the bootstrap direct engine.

Coverage kinds (reported separately, never conflated):
  direct      runtime engine logs in as a disposable, generated RESTRICTED role (real authentication, real privileges)
  pooled      runtime engines log in through PgBouncer as the bootstrap role (the only role in its auth file) and run
              every transaction under `SET LOCAL ROLE <restricted role>` (SIMULATED privileges: transaction-local role,
              bootstrap login, bootstrap role-level search_path). This proves privilege sufficiency and refusals through
              the pooler; it does NOT prove a restricted role can authenticate through PgBouncer.
Provisioning and DDL always run on the direct admin engine (the intended architecture).
"""
from __future__ import annotations

import os
import threading
import types
from dataclasses import dataclass, field
from typing import Callable, Optional

import psycopg
import pytest
from sqlalchemy import event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError, ProgrammingError

import api.store_sql as sq
import api.workspace_storage as wsg
from api.store_sql import SEED, SqlStore, WorkspaceSchema
from api.tests import test_pg_workspace_poc as base
from api.tests import test_store_contract as contract
from api.tests import workspace_poc as poc

pytestmark = pytest.mark.skipif(not (os.environ.get(poc.ENV_VAR) or "").strip(),
                                reason="opt-in: needs TEST_POSTGRES_URL (and TEST_PGBOUNCER_ENABLED=1 for pooled)")

SEED_PARTIES = [p["id"] for p in contract.SEED_DATA["parties"]]
STORE_TABLES = sorted(sq.workspace_tables())  # 5.7: production provisioning creates the hosted tables too


# ================================================================ audit helpers
class DdlWatch:
    """before_cursor_execute listener for RUNTIME engines: records the first keyword of any DDL / privilege statement.
    Never stores statement text or parameters. Intentional negative probes use separate, unwatched engines."""
    WORDS = frozenset({"CREATE", "ALTER", "DROP", "GRANT", "REVOKE", "TRUNCATE", "COMMENT", "REASSIGN", "SECURITY",
                       "REINDEX", "CLUSTER", "VACUUM", "IMPORT", "REFRESH"})

    def __init__(self):
        self.count, self.violations, self._lock = 0, [], threading.Lock()

    def attach(self, engine: Engine) -> "DdlWatch":
        event.listen(engine, "before_cursor_execute", self._on)
        return self

    def _on(self, _c, _cur, statement, _p, _ctx, _many) -> None:
        words = [m.split()[0].upper() for _r, m in poc._Scan.statements(statement or "") if m.split()]
        with self._lock:
            self.count += 1
            self.violations.extend(w for w in words if w in self.WORDS)


def simulate_role(engine: Engine, role: str) -> Engine:
    """Every transaction of `engine` first runs SET LOCAL ROLE <role> (transaction-scoped: allowed under transaction
    pooling, gone at COMMIT/ROLLBACK; the hygiene sweep checks nothing survives)."""
    q = poc.quote_ident(poc.checked_role(role))

    @event.listens_for(engine, "begin")
    def _set_local_role(conn):
        conn.exec_driver_sql(f"SET LOCAL ROLE {q}")
    return engine


@dataclass
class Env:
    kind: str                      # "direct" | "pooled"
    probe: Engine                  # bootstrap DIRECT engine (5.2 helper): preflight, snapshots, tracked cleanup
    admin: Engine                  # PRODUCTION admin engine (direct): provisioning, DDL, inspection
    tracker: object
    cp: object
    role: str                      # the disposable restricted runtime role
    expected_search_path: str
    runtimes: dict                 # name -> PRODUCTION runtime engine
    ddl: DdlWatch
    new_runtime_engine: Callable[..., Engine]  # an extra, UNWATCHED runtime engine (caller disposes)
    recorder: Optional[poc.StatementRecorder] = None
    driver_audit: Optional[poc.DriverSettingsAudit] = None
    sweep_engines: dict = field(default_factory=dict)
    hygiene_before: dict = field(default_factory=dict)


# ================================================================ environments
@pytest.fixture(scope="module")
def direct_env():
    url = poc.poc_database_url()  # validated before any connection; never falls back to anything else
    if url is None:
        pytest.skip("TEST_POSTGRES_URL is not set")
    with poc.sanitized_setup("creating the direct bootstrap engine"):
        probe = poc.make_shared_engine(url, pool_size=5, max_overflow=5, pool_timeout=30)
    tracker = poc.PooledTracker(probe)
    made: list = []
    verified, failed = False, []
    try:
        with poc.sanitized_setup("direct preflight"):
            search_path = poc.direct_preflight(probe)
        verified = True
        with poc.sanitized_setup("creating the control schema and the restricted runtime role"):
            cp = tracker.create_control()
            role, secret = tracker.create_runtime_role([])
        runtime_url = url.set(username=role, password=secret)  # URL repr masks the password
        del secret
        poc.validate_poc_url(runtime_url, runtime_role=role)  # fixture-side endpoint policy, before connecting

        def new_runtime_engine(**kw) -> Engine:
            return wsg.make_runtime_engine(runtime_url, connect_timeout=poc.CONNECT_TIMEOUT_S, **kw)
        with poc.sanitized_setup("creating the production engines"):
            admin = wsg.make_admin_engine(url, pool_size=3, max_overflow=3, connect_timeout=poc.CONNECT_TIMEOUT_S)
            made.append(admin)
            # the role has CONNECTION LIMIT 4: at most 3 here, leaving one for the unwatched negative-probe engines
            runtime = new_runtime_engine(pool_size=2, max_overflow=1, pool_timeout=30)
            made.append(runtime)
        audit, ddl = poc.DriverSettingsAudit().attach(runtime), DdlWatch().attach(runtime)
        yield Env("direct", probe, admin, tracker, cp, role, search_path, {"main": runtime}, ddl, new_runtime_engine,
                  driver_audit=audit)
    finally:
        for e in made:
            e.dispose()
        failed = tracker.drop_all() if verified else []
        probe.dispose()
    assert not failed, f"cleanup could not drop: {failed}"


_QUEUE = {"pool_size": 5, "max_overflow": 10, "pool_timeout": 30}
POOLED_RUNTIMES = {  # name -> (alias, kwargs); all SIMULATED as the restricted role
    "four": ("udyog_poc", _QUEUE),
    "single": ("udyog_poc_single", _QUEUE),
    "four_null": ("udyog_poc", {"nullpool": True}),
    "single_one": ("udyog_poc_single", {"pool_size": 1, "max_overflow": 0, "pool_timeout": 20}),
}
SWEEPS = {"udyog_poc": "sweep_four", "udyog_poc_single": "sweep_single"}  # NOT simulated: login-state observers


@pytest.fixture(scope="module")
def pooled_env():
    if not poc.pgbouncer_enabled():
        pytest.skip("TEST_PGBOUNCER_ENABLED=1 is not set")
    with poc.pooled_environment({}) as penv:  # validates every target, preflight, identity of all three aliases
        made: dict = {}
        try:
            with poc.sanitized_setup("creating the restricted role and the production engines"):
                role = penv.tracker.create_runtime_role([])[0]  # its password is never used here (no pooled login)
                admin = wsg.make_admin_engine(penv.direct_url, pool_size=3, max_overflow=3,
                                              connect_timeout=poc.CONNECT_TIMEOUT_S)
                made["admin"] = admin
                ddl = DdlWatch()

                def new_runtime_engine(alias="udyog_poc", simulate=True, **kw) -> Engine:
                    e = wsg.make_runtime_engine(penv.pooled(alias), connect_timeout=poc.CONNECT_TIMEOUT_S, **kw)
                    return simulate_role(e, role) if simulate else e
                for name, (alias, kw) in POOLED_RUNTIMES.items():
                    e = new_runtime_engine(alias, **kw)
                    made[name] = e
                    penv.driver_audit.attach(e)
                    penv.recorder.attach(e)
                    ddl.attach(e)
                sweeps = {}
                for alias, name in SWEEPS.items():
                    e = new_runtime_engine(alias, simulate=False, **_QUEUE)
                    made[name] = sweeps[alias] = e
                    penv.driver_audit.attach(e)
                    penv.recorder.attach(e)
            env = Env("pooled", penv.admin, admin, penv.tracker, penv.cp, role, penv.expected_search_path,
                      {n: made[n] for n in POOLED_RUNTIMES}, ddl, new_runtime_engine, penv.recorder,
                      penv.driver_audit, sweeps)
            for alias, e in sweeps.items():  # S13 (before): every backend of both pools, before any 5.3a pooled test
                with poc.sanitized_setup(f"hygiene sweep before ({alias})"):
                    rows = poc.backend_hygiene_sweep(e, poc.ALIAS_POOL_SIZE[alias])
                env.hygiene_before[alias] = poc.hygiene_problems(
                    rows, expected_search_path=penv.expected_search_path, expected_backends=poc.ALIAS_POOL_SIZE[alias])
            yield env
        finally:
            for e in made.values():
                e.dispose()
    assert not penv.cleanup_failures, f"cleanup could not drop: {penv.cleanup_failures}"


@pytest.fixture(autouse=True, scope="module")
def _reused_tests_use_the_bounded_registered_race():
    """Reused 5.2a tests call base.race; route it to poc.bounded_race (registered workers, termination checked), so
    tracked cleanup never drops a schema under a timed-out thread."""
    mp = pytest.MonkeyPatch()
    mp.setattr(base, "race", lambda n, fn, timeout=60: poc.bounded_race(n, fn, timeout=timeout))
    yield
    mp.undo()


class PG:
    """The `pg` object the reused 5.2a tests expect. .engine = the bootstrap direct engine (snapshots only);
    .runtime = the production runtime engine under test; .admin = the production admin engine."""

    def __init__(self, env: Env, runtime: str):
        self.env, self.kind, self.name = env, env.kind, runtime
        self.engine, self.admin, self.runtime = env.probe, env.admin, env.runtimes[runtime]
        self.tracker, self.cp, self.role = env.tracker, env.cp, env.role


@pytest.fixture
def pg(request):
    name = getattr(request, "param", "direct")
    if name == "direct":
        return PG(request.getfixturevalue("direct_env"), "main")
    return PG(request.getfixturevalue("pooled_env"), name)


def _provision(pg: PG, *, seed=True, runtime_role="granted", in_transaction=None) -> WorkspaceSchema:
    ws = WorkspaceSchema(pg.tracker.new_schema())  # generated by the tracker (secrets), recorded for cleanup
    wsg.provision_workspace_schema(pg.admin, ws, runtime_role=pg.role if runtime_role == "granted" else runtime_role,
                                   seed_path=SEED if seed else None, in_transaction=in_transaction)
    return ws


@pytest.fixture
def make_ws(pg):
    """Provision with the PRODUCTION primitive on the admin engine; return the PRODUCTION SqlStore.for_workspace."""
    made = []

    def make(*, seed=True, owner_phone="", engine=None, runtime_role="granted"):
        ws = _provision(pg, seed=seed, runtime_role=runtime_role)
        made.append(ws.name)
        return SqlStore.for_workspace(engine or pg.runtime, ws, owner_phone=owner_phone)
    yield make
    for name in made:
        pg.tracker.drop_schema(name)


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
def one_conn_engine(pg):
    """ONE client connection: direct = a new production runtime engine (real restricted login, 1/0);
    pooled = the simulated production runtime engine on the one-backend alias (1/0)."""
    if pg.kind == "direct":
        e = pg.env.new_runtime_engine(pool_size=1, max_overflow=0, pool_timeout=20)
        yield e
        e.dispose()
    else:
        yield pg.env.runtimes["single_one"]


# ================================================================ reused acceptance tests, on the production store
def _clone(fn, name):
    g = types.FunctionType(fn.__code__, fn.__globals__, name, fn.__defaults__, fn.__closure__)
    g.__kwdefaults__, g.__qualname__, g.__module__, g.__doc__ = fn.__kwdefaults__, name, __name__, fn.__doc__
    for k, v in fn.__dict__.items():
        g.__dict__[k] = list(v) if isinstance(v, list) else v
    return g


REGISTERED: dict[str, str] = {}


def _register(name, fn, targets):
    assert name.startswith("test_ws") and name not in globals(), name
    globals()[name] = pytest.mark.parametrize("pg", targets, indirect=True)(_clone(fn, name))
    REGISTERED[name] = fn.__name__


# S11: the 50 store-contract cases + the 4 protocol extras, bystander snapshot kept; direct (real role) and pooled
CONTRACT_TARGETS = ["direct", "four"]
for _n in base.P1_CONTRACT_TESTS:
    _register("test_ws_contract__" + _n[len("test_"):], getattr(contract, _n), CONTRACT_TARGETS)
P1_EXTRAS = ("test_p1_list_enquiries_materials_and_price_history", "test_p1_record_delivery_state_machine",
             "test_p1_save_settings_and_results_is_compare_and_set", "test_p1_seed_again_changes_nothing")
for _n in P1_EXTRAS:
    _register("test_ws_contract_extra__" + _n[len("test_"):], getattr(base, _n), CONTRACT_TARGETS)

# S12: identical ids and exactly-one-winner concurrency, multi-backend, single-backend and NullPool
ISOLATION_TARGETS = ["direct", "four", "single", "four_null"]
ISOLATION_TESTS = ("test_p2_identical_ids_hold_independent_records",
                   "test_p3_approval_decisions_have_one_winner_per_workspace",
                   "test_p3_delivery_claims_have_one_winner_per_workspace",
                   "test_p3_rate_decisions_have_one_winner_per_workspace",
                   "test_p3_settings_compare_and_set_and_ids_are_independent_per_workspace")
for _n in ISOLATION_TESTS:
    _register("test_ws_isolation__" + _n[len("test_"):], getattr(base, _n), ISOLATION_TARGETS)

# S12: one client connection shared by both workspaces (direct real role; pooled one-backend alias)
P4_TESTS = ("test_p4_alternating_workspaces_reuse_one_connection_without_leaking",
            "test_p4_rollbacks_and_errors_leave_the_next_workspace_operation_clean",
            "test_p4_contention_on_one_connection_serialises_without_crossing")
for _n in P4_TESTS:
    _register("test_ws_one_conn__" + _n[len("test_"):], getattr(base, _n), ["direct", "single_one"])

# S7: independent counters and seed markers; reseeding and concurrent seeding through the runtime engine
P8_TESTS = ("test_p8_seed_markers_and_counters_are_independent_and_reseeding_is_a_no_op",
            "test_p8_concurrent_seeding_of_one_unseeded_workspace_seeds_once")
for _n in P8_TESTS:
    _register("test_ws_seed__" + _n[len("test_"):], getattr(base, _n), ["direct", "four"])

EXPECTED_REUSED = len(base.P1_CONTRACT_TESTS) + len(P1_EXTRAS) + len(ISOLATION_TESTS) + len(P4_TESTS) + len(P8_TESTS)


def test_ws_registry_is_exact_and_nothing_is_collected_twice():
    assert len(base.P1_CONTRACT_TESTS) >= 40 and len(REGISTERED) == EXPECTED_REUSED
    assert not [n for n in globals() if n.startswith("test_") and not n.startswith("test_ws")]


def test_ws_registered_tests_run_on_the_production_store_not_the_poc_adapter(pg, make_ws):
    s = make_ws()
    assert type(s) is SqlStore and s.workspace is not None and s._owns_engine is False
    assert sq.engine_role(s.engine) == sq.RUNTIME_ENGINE and s.engine is pg.runtime


# ================================================================ S3: per-connection maps on a real database
@pytest.mark.parametrize("pg", ["direct", "four", "single"], indirect=True)
def test_ws_s3_concurrent_workspaces_never_cross_and_every_map_is_fresh_and_checked(pg, make_ws):
    stores = [make_ws(seed=False) for _ in range(4)] * 2
    checked = []

    def go(i):
        s = stores[i]
        for k in range(10):
            s.outbox_owner(f"{s.schema}:{i}:{k}", "run_s3")
            with s._read() as c:
                c.execute(select(sq.meta.c.key)).all()
                m = c.get_execution_options()["schema_translate_map"]
                assert sq.mapped_workspace(m) == s.workspace  # SQLAlchemy's "_none" alias accepted semantically
                assert m is not s.workspace.translate_map()
                checked.append(1)
        return True
    poc.bounded_race(8, go)
    assert len(checked) == 80
    for s in stores[:4]:
        msgs = s.owner_messages(100)
        assert len(msgs) == 20 and all(m.startswith(s.schema + ":") for m in msgs)


# ================================================================ S4: explicit inspection; existing schemas
def test_ws_s4_explicit_inspection_flags_only_the_broken_workspace(pg):
    a, b = _provision(pg, seed=False), _provision(pg, seed=False)
    try:
        col = next(c.name for c in sq.parties.columns if not c.primary_key)
        with pg.engine.begin() as c:
            c.execute(text(f"ALTER TABLE {poc.quote_ident(a.name)}.parties RENAME COLUMN "
                           f"{poc.quote_ident(col)} TO old_col"))
        with pytest.raises(sq.SchemaMismatchError) as e:
            sq.check_schema(pg.admin, a.name)
        assert a.name in str(e.value) and col in str(e.value) and b.name not in str(e.value)
        sq.check_schema(pg.admin, b.name)
        sq.check_schema(pg.admin)  # one-argument form: the default schema only (public holds no store tables)
        with pytest.raises(sq.InvalidWorkspaceSchema):
            sq.check_schema(pg.admin, "public")
    finally:
        pg.tracker.drop_schema(a.name)
        pg.tracker.drop_schema(b.name)


def test_ws_s4_provisioning_never_repairs_or_reuses_an_existing_schema(pg):
    name = pg.tracker.new_schema()
    q = poc.quote_ident(name)
    try:
        with pg.engine.begin() as c:
            c.execute(text(f"CREATE SCHEMA {q}"))
            c.execute(text(f"CREATE TABLE {q}.parties (id text PRIMARY KEY)"))
        with pytest.raises(ProgrammingError) as e:
            wsg.provision_workspace_schema(pg.admin, WorkspaceSchema(name), runtime_role=pg.role)
        assert isinstance(e.value.orig, psycopg.errors.DuplicateSchema)
        with pg.engine.connect() as c:
            assert c.execute(text("SELECT count(*) FROM pg_tables WHERE schemaname = :n"), {"n": name}).scalar() == 1
            assert c.execute(text("SELECT count(*) FROM information_schema.columns WHERE table_schema = :n"),
                             {"n": name}).scalar() == 1
        with pytest.raises(sq.SchemaMismatchError):  # and the explicit check fails it closed
            sq.check_schema(pg.admin, name)
    finally:
        pg.tracker.drop_schema(name)


# ================================================================ S6: atomic provisioning
def _schema_facts(pg, name: str) -> dict:
    with pg.engine.connect() as c:
        return {
            "schema": c.execute(text("SELECT count(*) FROM pg_namespace WHERE nspname = :n"), {"n": name}).scalar(),
            "relations": c.execute(text("SELECT count(*) FROM pg_class k JOIN pg_namespace n ON n.oid = k.relnamespace"
                                        " WHERE n.nspname = :n"), {"n": name}).scalar(),
            "grants": c.execute(text("SELECT count(*) FROM information_schema.role_table_grants "
                                     "WHERE table_schema = :n AND grantee = :r"), {"n": name, "r": pg.role}).scalar(),
            "control_rows": c.execute(select(pg.cp.workspaces.c.id).where(pg.cp.workspaces.c.schema_name == name))
            .all(),
        }


def _control_writer(pg, ws: WorkspaceSchema, wid: str):
    def write(c):  # trusted internal extension: explicitly schema-qualified control table
        c.execute(pg.cp.workspaces.insert().values(id=wid, schema_name=ws.name, state="ready"))
    return write


def test_ws_s6_successful_provisioning_is_complete_and_runtime_privileges_are_minimal(pg):
    ws = WorkspaceSchema(pg.tracker.new_schema())
    try:
        wsg.provision_workspace_schema(pg.admin, ws, runtime_role=pg.role,
                                       in_transaction=_control_writer(pg, ws, f"wsid_{ws.name}"))
        q = poc.quote_ident(ws.name)
        with pg.engine.connect() as c:
            tables = sorted(c.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = :n"),
                                      {"n": ws.name}).scalars())
            assert tables == STORE_TABLES  # the control table did NOT land in the workspace
            assert c.execute(text(f"SELECT value FROM {q}.id_counter WHERE name = :n"),
                             {"n": sq.COUNTER}).scalar_one() >= 0
            assert sorted(c.execute(text(f"SELECT key FROM {q}.meta")).scalars()) == \
                ["seed:steel_brackets.json", "seed_price_history:steel_brackets.json"]
            owners = c.execute(text("SELECT DISTINCT pg_get_userbyid(k.relowner) FROM pg_class k JOIN pg_namespace n "
                                    "ON n.oid = k.relnamespace WHERE n.nspname = :n"), {"n": ws.name}).scalars().all()
            schema_owner = c.execute(text("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = :n"),
                                     {"n": ws.name}).scalar_one()
            assert pg.role not in owners and schema_owner != pg.role
            for t in STORE_TABLES:
                got = {p: c.execute(text("SELECT has_table_privilege(:r, :t, :p)"),
                                    {"r": pg.role, "t": f"{q}.{t}", "p": p}).scalar()
                       for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")}
                append_only = t in wsg.APPEND_ONLY_TABLES  # 5.7: hosted_audit holds no UPDATE for the runtime role
                assert got == {"SELECT": True, "INSERT": True, "UPDATE": not append_only, "DELETE": False,
                               "TRUNCATE": False, "REFERENCES": False, "TRIGGER": False}, t
            assert c.execute(text("SELECT has_schema_privilege(:r, :n, 'USAGE'), has_schema_privilege(:r, :n, "
                                  "'CREATE')"), {"r": pg.role, "n": ws.name}).one() == (True, False)
            seqs = c.execute(text("SELECT bool_and(has_sequence_privilege(:r, k.oid, 'USAGE')), count(*) FROM pg_class"
                                  " k JOIN pg_namespace n ON n.oid = k.relnamespace WHERE n.nspname = :n AND "
                                  "k.relkind = 'S'"), {"r": pg.role, "n": ws.name}).one()
            assert seqs[1] >= 1 and seqs[0] is True
        assert [r.id for r in _schema_facts(pg, ws.name)["control_rows"]] == [f"wsid_{ws.name}"]
        s = SqlStore.for_workspace(pg.runtime, ws)
        assert [p.id for p in s.list_parties()] == SEED_PARTIES
    finally:
        pg.tracker.drop_schema(ws.name)
        with pg.engine.begin() as c:
            c.execute(pg.cp.workspaces.delete().where(pg.cp.workspaces.c.schema_name == ws.name))


class InjectedFailure(RuntimeError):
    pass


FAIL_POINTS = (*wsg.PROVISIONING_PHASES, "mid_seed", "inside_extension_after_write", "extension_tries_commit",
               "extension_tries_session_set")


@pytest.mark.parametrize("fail_at", FAIL_POINTS)
def test_ws_s6_a_failure_at_any_phase_leaves_nothing_and_the_name_can_be_provisioned_again(pg, monkeypatch, fail_at):
    ws = WorkspaceSchema(pg.tracker.new_schema())
    wid = f"wsid_{ws.name}"
    writer = _control_writer(pg, ws, wid)
    extension = writer
    if fail_at in wsg.PROVISIONING_PHASES:
        def boom(phase):
            if phase == fail_at:
                raise InjectedFailure(phase)
        monkeypatch.setattr(wsg, "_after_phase", boom)
    elif fail_at == "mid_seed":  # after parties, recipes, settings and material rates were inserted
        def seed_freight_fails(self, c, items):
            raise InjectedFailure("mid seed")
        monkeypatch.setattr(SqlStore, "_seed_freight", seed_freight_fails)
    elif fail_at == "inside_extension_after_write":
        def extension(c):
            writer(c)
            raise InjectedFailure("extension")
    else:
        stmt = "COMMIT" if fail_at == "extension_tries_commit" else "SET search_path = public"

        def extension(c):
            writer(c)
            c.execute(text(stmt))
    try:
        with pytest.raises((InjectedFailure, wsg.ProvisioningRefused)):
            wsg.provision_workspace_schema(pg.admin, ws, runtime_role=pg.role, in_transaction=extension)
        assert _schema_facts(pg, ws.name) == {"schema": 0, "relations": 0, "grants": 0, "control_rows": []}
        monkeypatch.undo()
        wsg.provision_workspace_schema(pg.admin, ws, runtime_role=pg.role, in_transaction=writer)
        assert [p.id for p in SqlStore.for_workspace(pg.runtime, ws).list_parties()] == SEED_PARTIES
    finally:
        pg.tracker.drop_schema(ws.name)
        with pg.engine.begin() as c:
            c.execute(pg.cp.workspaces.delete().where(pg.cp.workspaces.c.schema_name == ws.name))


def test_ws_s6_concurrent_provisioning_of_one_name_has_one_winner_and_a_complete_workspace(pg):
    ws = WorkspaceSchema(pg.tracker.new_schema())

    def go(i):
        try:
            wsg.provision_workspace_schema(pg.admin, ws, runtime_role=pg.role,
                                           in_transaction=_control_writer(pg, ws, f"wsid_{i}_{ws.name}"))
            return "ok"
        except (IntegrityError, ProgrammingError) as e:
            return poc.safe_error(e)
    try:
        out = poc.bounded_race(4, go)
        assert out.count("ok") == 1, out
        assert all(o == "ok" or "UniqueViolation" in o or "DuplicateSchema" in o for o in out), out
        winner = out.index("ok")
        assert [r.id for r in _schema_facts(pg, ws.name)["control_rows"]] == [f"wsid_{winner}_{ws.name}"]
        s = SqlStore.for_workspace(pg.runtime, ws)
        assert [p.id for p in s.list_parties()] == SEED_PARTIES
        assert [r.id for r in s.rates_for("MS angle")] == ["rate_1", "rate_2", "rate_3", "rate_4"]
        sq.check_schema(pg.admin, ws.name)
    finally:
        pg.tracker.drop_schema(ws.name)
        with pg.engine.begin() as c:
            c.execute(pg.cp.workspaces.delete().where(pg.cp.workspaces.c.schema_name == ws.name))


def test_ws_s6_concurrent_provisioning_of_different_names_all_succeed_independently(pg):
    names = [WorkspaceSchema(pg.tracker.new_schema()) for _ in range(4)]
    try:
        poc.bounded_race(4, lambda i: wsg.provision_workspace_schema(pg.admin, names[i], runtime_role=pg.role))
        stores = [SqlStore.for_workspace(pg.runtime, ws) for ws in names]
        assert [s.new_id("run") for s in stores] == ["run_7"] * 4  # independent counters
        stores[0].outbox_owner("only in the first", "run_s6")
        assert [s.owner_messages() for s in stores] == [["only in the first"], [], [], []]
    finally:
        for ws in names:
            pg.tracker.drop_schema(ws.name)


def test_ws_s7_seed_path_none_gives_tables_and_counter_only_and_runtime_seeding_is_idempotent(pg, make_ws):
    s = make_ws(seed=False)
    assert s.list_parties() == [] and s.new_id("run") == "run_1"
    with s._read() as c:
        assert c.execute(select(sq.meta.c.key)).all() == []
    s.seed()
    s.seed()
    assert [p.id for p in s.list_parties()] == SEED_PARTIES


# ================================================================ S8: engine ownership on a real database
@pytest.mark.parametrize("pg", ["direct", "four"], indirect=True)
def test_ws_s8_a_workspace_store_close_never_disposes_the_shared_runtime_engine(pg, make_ws):
    a, b = make_ws(), make_ws()
    a.list_parties()
    pool = pg.runtime.pool
    assert pool.checkedin() >= 1
    a.close()
    a.close()
    assert pg.runtime.pool is pool and pool.checkedin() >= 1  # not disposed: same pool, idle connections kept
    assert [p.id for p in b.list_parties()] == SEED_PARTIES and [p.id for p in a.list_parties()] == SEED_PARTIES
    assert pool.checkedout() == 0


def test_ws_s8_shared_engines_owns_and_disposes_both_engines_once(direct_env):
    se = wsg.SharedEngines(direct_env.new_runtime_engine(pool_size=1, max_overflow=0),
                           wsg.make_admin_engine(direct_env.probe.url, pool_size=1, max_overflow=0))  # no connect yet
    ws = WorkspaceSchema(direct_env.tracker.new_schema())
    try:
        wsg.provision_workspace_schema(se.admin, ws, runtime_role=direct_env.role)
        s1, s2 = SqlStore.for_workspace(se.runtime, ws), SqlStore.for_workspace(se.runtime, ws)
        s1.outbox_owner("one", "run_s8")
        s1.close()
        assert s2.owner_messages() == ["one"]
        rt, ad = se.runtime, se.admin
        assert rt.pool.checkedin() == 1 and ad.pool.checkedin() == 1
        se.close()
        se.close()
        assert rt.pool.checkedin() == 0 and ad.pool.checkedin() == 0
        with pytest.raises(wsg.EnginesClosed):
            se.runtime
    finally:
        se.close()
        direct_env.tracker.drop_schema(ws.name)


# ================================================================ S9: the admin/runtime boundary, enforced
@pytest.mark.parametrize("pg", ["direct", "four"], indirect=True)
def test_ws_s9_provisioning_refuses_the_runtime_engine_before_any_statement(pg):
    name = pg.tracker.new_schema()
    with pytest.raises(sq.WrongEngineRole):
        wsg.provision_workspace_schema(pg.runtime, WorkspaceSchema(name))
    with pytest.raises(sq.WrongEngineRole):
        SqlStore.for_workspace(pg.admin, WorkspaceSchema(name))
    assert _schema_facts(pg, name)["schema"] == 0
    pg.tracker.drop_schema(name)


def test_ws_s9_a_forged_admin_tag_on_the_restricted_login_still_cannot_provision(direct_env):
    """Defence in depth: even if the role tag were forged, the restricted role cannot CREATE SCHEMA."""
    raw = direct_env.new_runtime_engine(nullpool=True)
    forged = raw.execution_options(**{sq.ENGINE_ROLE_OPTION: sq.ADMIN_ENGINE})
    name = direct_env.tracker.new_schema()
    try:
        with pytest.raises(ProgrammingError) as e:
            wsg.provision_workspace_schema(forged, WorkspaceSchema(name))
        assert isinstance(e.value.orig, psycopg.errors.InsufficientPrivilege)
        with direct_env.probe.connect() as c:
            assert c.execute(text("SELECT count(*) FROM pg_namespace WHERE nspname = :n"), {"n": name}).scalar() == 0
    finally:
        raw.dispose()
        direct_env.tracker.drop_schema(name)


# ================================================================ S10: runtime privileges
def test_ws_s10_the_direct_restricted_login_passes_verification(direct_env):
    """REAL authenticated restricted role (direct). Checks the role attributes, effective memberships, grants and
    role-level settings that every connection of this login shares, observed on one connection."""
    report = wsg.verify_runtime_restrictions(direct_env.runtimes["main"])
    assert report.user == direct_env.role and report.problems == ()
    assert all("TEMPORARY" in w for w in report.warnings)


def test_ws_s10_the_bootstrap_login_as_a_runtime_engine_is_refused_without_values(direct_env):
    e = wsg.make_runtime_engine(direct_env.probe.url, nullpool=True, connect_timeout=poc.CONNECT_TIMEOUT_S)
    try:
        with pytest.raises(wsg.RuntimeNotRestricted) as err:
            wsg.verify_runtime_restrictions(e)
        msg = str(err.value)
        assert poc.ALLOWED_BOOTSTRAP_USER not in msg and "55432" not in msg and "search_path" in msg
    finally:
        e.dispose()


def test_ws_s10_pooled_role_simulation_is_reported_as_not_a_restricted_login(pooled_env):
    """SIMULATED coverage only: the effective role is the restricted role (no superuser or bypass problems), but the
    check correctly reports that the login differs; actual restricted-role pooled login is NOT covered."""
    report = wsg.check_runtime_restrictions(pooled_env.runtimes["four"])
    assert report.user == pooled_env.role
    assert any("SET ROLE" in p for p in report.problems)
    assert not any(w in p for p in report.problems for w in ("superuser", "row security", "owns", "create schemas"))


@pytest.mark.parametrize("pg", ["direct", "four"], indirect=True)
def test_ws_s10_authorised_tables_work_and_everything_else_fails_closed(pg, make_ws):
    granted, ungranted = make_ws(), make_ws(runtime_role=None)
    assert [p.id for p in granted.list_parties()] == SEED_PARTIES  # authorised workspace tables
    with pytest.raises(ProgrammingError) as e:  # a schema never granted to the runtime role
        ungranted.list_parties()
    assert isinstance(e.value.orig, psycopg.errors.InsufficientPrivilege)
    q = poc.quote_ident(granted.schema)
    raw = pg.env.new_runtime_engine(nullpool=True) if pg.kind == "direct" else \
        pg.env.new_runtime_engine("udyog_poc", nullpool=True)  # UNWATCHED: these probes are deliberate
    try:
        probes = {
            "untranslated": ("SELECT count(*) FROM parties", psycopg.errors.UndefinedTable),
            "delete": (f"DELETE FROM {q}.parties", psycopg.errors.InsufficientPrivilege),
            "truncate": (f"TRUNCATE {q}.owner_outbox", psycopg.errors.InsufficientPrivilege),
            "create table": (f"CREATE TABLE {q}.intruder (a int)", psycopg.errors.InsufficientPrivilege),
            "alter table": (f"ALTER TABLE {q}.parties ADD COLUMN intruder int",
                            psycopg.errors.InsufficientPrivilege),
            "create schema": (f"CREATE SCHEMA {poc.quote_ident(poc.new_workspace_schema())}",
                              psycopg.errors.InsufficientPrivilege),
        }
        for what, (sql, expected) in probes.items():
            with raw.connect() as c:
                with pytest.raises(DBAPIError) as e:
                    c.execute(text(sql))
                assert isinstance(e.value.orig, expected), what
        with raw.connect() as c:  # an untranslated store statement does not reach any workspace
            with pytest.raises(ProgrammingError) as e:
                c.execute(select(sq.meta))
            assert isinstance(e.value.orig, psycopg.errors.UndefinedTable)
    finally:
        raw.dispose()
    pg.tracker.revoke_schema(pg.role, granted.schema)  # revocation takes effect on the next transaction
    with pytest.raises(ProgrammingError) as e:
        granted.list_parties()
    assert isinstance(e.value.orig, psycopg.errors.InsufficientPrivilege)


# ================================================================ S15: credential-safe errors on a real target
def test_ws_s15_an_authentication_failure_does_not_reveal_the_attempted_password(direct_env):
    wrong = "wrong-" + os.urandom(6).hex()
    e = wsg.make_runtime_engine(direct_env.probe.url.set(username=direct_env.role, password=wrong), nullpool=True,
                                connect_timeout=poc.CONNECT_TIMEOUT_S)
    try:
        with pytest.raises(DBAPIError) as err:
            with e.connect():
                pass
        assert wrong not in str(err.value) and wrong not in repr(e.url) and wrong not in repr(e)
    finally:
        e.dispose()


# ================================================================ S9 / S13: audits, LAST in this module
def test_ws_zz_s9_the_direct_runtime_engine_sent_no_ddl_and_had_safe_driver_settings(direct_env):
    assert direct_env.ddl.count > 0 and direct_env.ddl.violations == []
    assert direct_env.driver_audit.checked > 0 and direct_env.driver_audit.violations == []


def test_ws_zz_s13_pooled_audit_and_backend_hygiene_after_the_suite(pooled_env):
    assert pooled_env.hygiene_before == {alias: [] for alias in SWEEPS}, pooled_env.hygiene_before
    assert pooled_env.ddl.count > 0 and pooled_env.ddl.violations == []
    assert pooled_env.recorder.count > 0 and pooled_env.recorder.violations == []
    assert pooled_env.driver_audit.checked > 0 and pooled_env.driver_audit.violations == []
    for alias, e in pooled_env.sweep_engines.items():
        rows = poc.backend_hygiene_sweep(e, poc.ALIAS_POOL_SIZE[alias])
        assert poc.hygiene_problems(rows, expected_search_path=pooled_env.expected_search_path,
                                    expected_backends=poc.ALIAS_POOL_SIZE[alias]) == [], alias
    assert not poc.live_workers()
