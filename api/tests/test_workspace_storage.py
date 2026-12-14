"""Batch 5.3a: production workspace storage, DATABASE-FREE tests. OWNER: Tarang.

Exercises the production code (api.store_sql.SqlStore / WorkspaceSchema / check_schema, api.workspace_storage). No
PostgreSQL connection is ever made: PostgreSQL engines are created but never connected (a connect would fail the
test), SQLite covers the legacy store, and fakes stand in for connections where only the wiring is under test.
The real-database half is test_workspace_storage_pg.py (opt-in).
"""
from __future__ import annotations

import dataclasses
import threading
from contextlib import contextmanager

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.dialects import postgresql

import api.store_sql as sq
import api.workspace_storage as wsg
from api.store_sql import SqlStore, WorkspaceSchema

PG_PLACEHOLDER = "postgresql://runtime_user:placeholder-not-a-secret@127.0.0.1:1/nowhere"


def _never_connect(engine):
    @event.listens_for(engine, "connect")
    def _fail(*_a):
        raise AssertionError("this test must not connect")
    return engine


@pytest.fixture
def runtime_engine():
    e = _never_connect(wsg.make_runtime_engine(PG_PLACEHOLDER))
    yield e
    e.dispose()


@pytest.fixture
def admin_engine():
    e = _never_connect(wsg.make_admin_engine(PG_PLACEHOLDER))
    yield e
    e.dispose()


# ================================================================ S1: legacy SqlStore is unchanged
def test_s1_legacy_sqlite_store_keeps_its_attributes_ownership_and_behaviour(tmp_path):
    url = f"sqlite:///{(tmp_path / 'legacy.db').as_posix()}"
    s = SqlStore(url, owner_phone="910000000099")
    try:
        assert s.url == url and s.engine.dialect.name == "sqlite" and s._owns_engine is True
        assert s.workspace is None and s.schema is None
        with s._read() as c:
            assert "schema_translate_map" not in c.get_execution_options()
        assert s.list_parties() == []  # the constructor never seeds
        s.seed()
        before = [p.id for p in s.list_parties()]
        s.seed()  # idempotent
        assert [p.id for p in s.list_parties()] == before and len(before) == 9
        assert s.settings().owner_phone == "910000000099" and s.new_id("run") == "run_7"
    finally:
        s.close()
    assert s.engine.pool.checkedout() == 0


def test_s1_legacy_in_memory_sqlite_still_uses_one_shared_connection():
    s = SqlStore("sqlite://")
    try:
        s.seed()
        assert len(s.list_parties()) == 9
        assert type(s.engine.pool).__name__ == "StaticPool"
    finally:
        s.close()


def test_s1_one_argument_check_schema_is_unchanged(tmp_path):
    s = SqlStore(f"sqlite:///{(tmp_path / 'c.db').as_posix()}")
    try:
        sq.check_schema(s.engine)
        sq.check_schema(s.engine, None)
        with s.engine.begin() as c:
            c.execute(text("CREATE TABLE IF NOT EXISTS probe_x (a int)"))
            c.execute(text("ALTER TABLE parties RENAME TO parties_old"))
            c.execute(text("CREATE TABLE parties (id TEXT PRIMARY KEY)"))
        with pytest.raises(sq.SchemaMismatchError) as e:
            sq.check_schema(s.engine)
        assert "Point DATABASE_URL at a new database" in str(e.value)  # the legacy message
    finally:
        s.close()


def test_s1_a_mid_seed_failure_still_stores_nothing_and_the_hook_is_the_same(tmp_path, monkeypatch):
    s = SqlStore(f"sqlite:///{(tmp_path / 'm.db').as_posix()}")
    try:
        def boom(self, c, items):
            raise RuntimeError("mid seed")
        monkeypatch.setattr(SqlStore, "_seed_freight", boom)  # the failure-injection point the PoC uses
        with pytest.raises(RuntimeError):
            s.seed()
        assert s.list_parties() == []
    finally:
        s.close()


# ================================================================ S2: workspace identity
def test_s2_generated_workspace_schemas_are_valid_unique_and_immutable():
    names = {WorkspaceSchema.generate().name for _ in range(200)}
    assert len(names) == 200 and all(sq.WORKSPACE_SCHEMA_PATTERN.fullmatch(n) for n in names)
    w = WorkspaceSchema.generate()
    with pytest.raises(dataclasses.FrozenInstanceError):
        w.name = "ws_0000000000000000"
    assert WorkspaceSchema(w.name) == w and hash(WorkspaceSchema(w.name)) == hash(w)


@pytest.mark.parametrize("bad", ["public", "pg_catalog", "information_schema", "WS_0123456789ABCDEF",
                                 "ws_0123456789abcde", "ws_0123456789abcdef0", "ws_0123456789abcdeg",
                                 "ws_0123456789abcdef\n", " ws_0123456789abcdef", 'ws_0123456789abcdef"; DROP --',
                                 "poc_ctl_0123456789abcdef", "", None, 123, b"ws_0123456789abcdef"])
def test_s2_anything_but_the_generated_form_is_refused_without_echoing_it(bad):
    with pytest.raises(sq.InvalidWorkspaceSchema) as e:
        WorkspaceSchema(bad)
    assert "DROP" not in str(e.value) and "ABCDEF" not in str(e.value)


def test_s2_translate_map_is_a_new_dict_every_time():
    w = WorkspaceSchema.generate()
    m1, m2 = w.translate_map(), w.translate_map()
    assert m1 == m2 == {None: w.name} and m1 is not m2
    m1["_none"] = "changed"
    assert w.translate_map() == {None: w.name}


# ================================================================ S3: the "_none" alias, semantically
W = WorkspaceSchema("ws_0123456789abcdef")
OTHER = "ws_fedcba9876543210"


def _render(stmt, mapping):
    return str(stmt.compile(dialect=postgresql.dialect(), schema_translate_map=mapping,
                            compile_kwargs={}, render_schema_translate=True))


def test_s3_sqlalchemy_writes_its_alias_into_the_map_and_the_check_still_accepts_it():
    m = W.translate_map()
    sql = _render(select(sq.parties), m)
    assert f"{W.name}.parties" in sql
    assert m == {None: W.name, "_none": W.name}  # SQLAlchemy mutated the dict it was given
    assert sq.mapped_workspace(m) == W


@pytest.mark.parametrize("mapping", [None, {}, {"_none": W.name}, [W.name], W.name,
                                     {None: W.name, "_none": OTHER}, {None: "public"}, {None: None},
                                     {None: W.name, "poc_ctl_0123456789abcdef": OTHER},
                                     {None: W.name, "public": OTHER}, {None: W.name, "_none": W.name, "x": "y"}])
def test_s3_every_other_map_is_refused(mapping):
    with pytest.raises(sq.UnsafeTranslateMap):
        sq.mapped_workspace(mapping)


def test_s3_concurrent_rendering_with_per_connection_maps_never_crosses_workspaces():
    schemas = [WorkspaceSchema.generate() for _ in range(8)]
    errors, barrier = [], threading.Barrier(8)

    def go(i):
        try:
            barrier.wait(10)
            for _ in range(200):
                m = schemas[i].translate_map()
                assert f"{schemas[i].name}.approvals" in _render(select(sq.approvals), m)
                assert sq.mapped_workspace(m) == schemas[i]
        except BaseException as e:  # noqa: BLE001
            errors.append(type(e).__name__)
    ts = [threading.Thread(target=go, args=(i,), daemon=True) for i in range(8)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert not errors and not any(t.is_alive() for t in ts)


# ================================================================ for_workspace: borrows, never initialises
class _FakeConn:
    def __init__(self, log):
        self.log, self.opts = log, {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.log.append("closed")

    def execution_options(self, **kw):
        self.opts.update(kw)
        return self

    def get_execution_options(self):
        return self.opts

    @contextmanager
    def begin(self):
        self.log.append("begin")
        yield


class _FakeRuntimeEngine:
    """Only what for_workspace and _write/_read touch. dispose() must never be called by a workspace store."""

    class dialect:  # noqa: N801
        name = "postgresql"

    def __init__(self, role=sq.RUNTIME_ENGINE):
        self.role, self.log, self.conns = role, [], []

    def get_execution_options(self):
        return {sq.ENGINE_ROLE_OPTION: self.role}

    def connect(self):
        c = _FakeConn(self.log)
        self.conns.append(c)
        return c

    def dispose(self):
        raise AssertionError("a workspace store disposed the shared engine")


def test_for_workspace_makes_no_connection_and_runs_no_ddl(runtime_engine):
    s = SqlStore.for_workspace(runtime_engine, W, owner_phone="910000000099")
    assert (s.workspace, s.schema, s.url, s._owns_engine) == (W, W.name, None, False)
    assert s.engine is runtime_engine and runtime_engine.pool.checkedout() == 0
    s.close()  # must not dispose: the never-connect listener is still attached and the pool untouched
    assert s.engine is runtime_engine


def test_every_workspace_connection_gets_a_fresh_checked_map_and_close_never_disposes():
    eng = _FakeRuntimeEngine()
    s = SqlStore.for_workspace(eng, W)
    with s._write() as c1:
        assert c1.opts["store_write"] is True
    with s._read() as c2:
        pass
    m1, m2 = eng.conns[0].opts["schema_translate_map"], eng.conns[1].opts["schema_translate_map"]
    assert m1 == m2 == {None: W.name} and m1 is not m2
    assert "store_write" not in eng.conns[1].opts
    s.close()  # _FakeRuntimeEngine.dispose would raise


@pytest.mark.parametrize("engine_factory", [
    lambda: _never_connect(wsg.make_admin_engine(PG_PLACEHOLDER)),
    lambda: _FakeRuntimeEngine(role=None),
    lambda: _FakeRuntimeEngine(role=sq.ADMIN_ENGINE),
])
def test_for_workspace_refuses_anything_but_a_runtime_engine(engine_factory):
    with pytest.raises(sq.WrongEngineRole):
        SqlStore.for_workspace(engine_factory(), W)


def test_for_workspace_refuses_untagged_sqlite_and_plain_strings(tmp_path):
    legacy = SqlStore(f"sqlite:///{(tmp_path / 'x.db').as_posix()}")
    try:
        with pytest.raises(ValueError):
            SqlStore.for_workspace(legacy.engine, W)
    finally:
        legacy.close()
    with pytest.raises(TypeError):
        SqlStore.for_workspace(_FakeRuntimeEngine(), W.name)


# ================================================================ S5: caller-owned initialisation and seeding
def test_s5_helpers_run_in_the_callers_transaction_and_never_end_it(tmp_path):
    s = SqlStore(f"sqlite:///{(tmp_path / 's5.db').as_posix()}")
    try:
        with s.engine.connect() as c:
            c.execution_options(store_write=True)
            tx = c.begin()
            dbapi = c.connection.dbapi_connection
            s._init_counter_in(c)
            s._seed_in(c)
            assert c.get_transaction() is tx and tx.is_active and c.connection.dbapi_connection is dbapi
            assert len(c.execute(select(sq.parties)).all()) == 9  # visible inside the caller's transaction
            tx.rollback()
        assert s.list_parties() == []  # nothing was committed by the helpers
    finally:
        s.close()


def test_s5_seed_still_parses_before_opening_its_transaction(tmp_path, monkeypatch):
    s = SqlStore(f"sqlite:///{(tmp_path / 'p.db').as_posix()}")
    try:
        opened = []
        monkeypatch.setattr(SqlStore, "_write", lambda self: opened.append(1) or pytest.fail("opened too early"))
        with pytest.raises(FileNotFoundError):
            s.seed(tmp_path / "missing.json")
        assert opened == []
    finally:
        monkeypatch.undo()
        s.close()


# ================================================================ S8: engine ownership and lifecycle
def test_s8_factories_tag_their_role_hide_parameters_and_never_prepare(monkeypatch):
    seen = []
    real = wsg.create_engine
    monkeypatch.setattr(wsg, "create_engine", lambda url, **kw: seen.append(kw) or real(url, **kw))
    rt, ad = wsg.make_runtime_engine(PG_PLACEHOLDER, pool_size=4), wsg.make_admin_engine(PG_PLACEHOLDER)
    try:
        assert sq.engine_role(rt) == "runtime" and sq.engine_role(ad) == "admin"
        for kw in seen:
            assert kw["connect_args"] == {"prepare_threshold": None, "connect_timeout": 10}
            assert kw["hide_parameters"] is True and kw["pool_pre_ping"] is True
        assert seen[0]["pool_size"] == 4 and "poolclass" not in seen[0]
        nul = wsg.make_runtime_engine(PG_PLACEHOLDER, nullpool=True)
        assert seen[-1]["poolclass"] is wsg.NullPool and "pool_size" not in seen[-1]
        nul.dispose()
    finally:
        rt.dispose()
        ad.dispose()


@pytest.mark.parametrize("bad", ["sqlite:///x.db", "not a url placeholder-not-a-secret", "mysql://u:p@h/d"])  # secret-scan: allow deliberate fake invalid-driver URL for refusal test
def test_s8_factories_refuse_non_postgresql_and_never_echo_the_url(bad):
    with pytest.raises(wsg.StorageConfigError) as e:
        wsg.make_runtime_engine(bad)
    assert "placeholder-not-a-secret" not in str(e.value) and "x.db" not in str(e.value)
    assert e.value.__cause__ is None


def test_s8_the_driver_check_refuses_prepared_statements_and_autocommit():
    from types import SimpleNamespace as NS
    wsg._check_driver_settings(NS(prepare_threshold=None, autocommit=False), None)
    for bad in (NS(prepare_threshold=0, autocommit=False), NS(prepare_threshold=None, autocommit=True),
                NS(autocommit=False)):
        with pytest.raises(wsg.UnsafeDriverSettings):
            wsg._check_driver_settings(bad, None)


def test_s8_shared_engines_owns_both_closes_once_and_refuses_after_close(runtime_engine, admin_engine, monkeypatch):
    calls = []
    for name, e in (("runtime", runtime_engine), ("admin", admin_engine)):
        monkeypatch.setattr(e, "dispose", lambda n=name: calls.append(n))
    se = wsg.SharedEngines(runtime_engine, admin_engine)
    store = SqlStore.for_workspace(se.runtime, W)
    store.close()
    assert calls == []  # the store borrowed; it never disposed
    se.close()
    se.close()
    assert calls == ["runtime", "admin"] and se.closed
    with pytest.raises(wsg.EnginesClosed):
        se.runtime
    with pytest.raises(wsg.EnginesClosed):
        se.admin


def test_s8_close_still_disposes_the_admin_engine_when_the_runtime_dispose_fails(runtime_engine, admin_engine,
                                                                                monkeypatch):
    calls = []
    monkeypatch.setattr(runtime_engine, "dispose", lambda: (_ for _ in ()).throw(OSError("x")))
    monkeypatch.setattr(admin_engine, "dispose", lambda: calls.append("admin"))
    se = wsg.SharedEngines(runtime_engine, admin_engine)
    with pytest.raises(wsg.StorageConfigError) as e:
        se.close()
    assert calls == ["admin"] and "OSError" in str(e.value)
    se.close()  # already closed: no second attempt


def test_s8_shared_engines_refuses_swapped_or_identical_engines(runtime_engine, admin_engine):
    for rt, ad in ((admin_engine, runtime_engine), (runtime_engine, runtime_engine), (admin_engine, admin_engine)):
        with pytest.raises(sq.WrongEngineRole):
            wsg.SharedEngines(rt, ad)


def test_s8_open_disposes_the_runtime_engine_when_the_admin_engine_cannot_be_created(monkeypatch):
    disposed = []
    real = wsg.make_runtime_engine

    def runtime(url, **kw):
        e = real(url, **kw)
        real_dispose = e.dispose
        e.dispose = lambda: (disposed.append("runtime"), real_dispose())
        return e
    monkeypatch.setattr(wsg, "make_runtime_engine", runtime)
    with pytest.raises(wsg.StorageConfigError):
        wsg.SharedEngines.open(PG_PLACEHOLDER, "sqlite:///admin.db")
    assert disposed == ["runtime"]


# ================================================================ S9: the provisioning boundary (before connecting)
def test_s9_provisioning_refuses_anything_but_an_admin_engine_before_connecting(runtime_engine):
    for engine in (runtime_engine, _FakeRuntimeEngine(role=None)):
        with pytest.raises(sq.WrongEngineRole):
            wsg.provision_workspace_schema(engine, W)


@pytest.mark.parametrize("role", ["public", "pg_read_all_data", "Robert", "x;drop", "a b", "", "9abc", 0,
                                  "x" * 64, 'role"'])
def test_s9_provisioning_refuses_bad_runtime_role_names_before_connecting(admin_engine, role):
    with pytest.raises(wsg.InvalidRoleName):
        wsg.provision_workspace_schema(admin_engine, W, runtime_role=role)


def test_s9_provisioning_refuses_a_plain_string_schema_and_a_non_callable_extension(admin_engine):
    with pytest.raises(TypeError):
        wsg.provision_workspace_schema(admin_engine, W.name)
    with pytest.raises(TypeError):
        wsg.provision_workspace_schema(admin_engine, W, in_transaction="not callable")


def test_s9_provisioning_parses_the_seed_before_connecting(admin_engine, tmp_path):
    with pytest.raises(FileNotFoundError):  # the never-connect listener would turn a connection into a failure
        wsg.provision_workspace_schema(admin_engine, W, seed_path=tmp_path / "missing.json")


def test_s9_the_extension_proxy_executes_only_and_refuses_transaction_or_session_control():
    executed = []

    class C:
        def execute(self, stmt, params=None):
            executed.append(str(stmt))
    proxy = wsg._ExtensionConnection(C())
    proxy.execute(text("INSERT INTO x VALUES (1)"))
    for bad in ("COMMIT", " rollback", "BEGIN", "SAVEPOINT a", "RELEASE a", "PREPARE TRANSACTION 'x'", "END",
                "SET search_path = x", "SET LOCAL role x", "RESET ALL", "DISCARD ALL", "START TRANSACTION"):
        with pytest.raises(wsg.ProvisioningRefused):
            proxy.execute(text(bad))
    assert executed == ["INSERT INTO x VALUES (1)"]
    for attr in ("commit", "rollback", "close", "begin", "invalidate", "connection"):
        assert not hasattr(proxy, attr)


def test_s9_identifier_quoting_accepts_only_validated_names(admin_engine):
    assert wsg.quote_identifier(admin_engine, W.name) == f'"{W.name}"'
    for bad in ('x"; DROP', "UPPER", "a-b", ""):
        with pytest.raises(wsg.InvalidRoleName):
            wsg.quote_identifier(admin_engine, bad)


def test_s9_the_phase_seam_covers_every_documented_phase():
    import inspect
    src = inspect.getsource(wsg.provision_workspace_schema)
    assert all(f'_after_phase("{p}")' in src for p in wsg.PROVISIONING_PHASES)
    assert wsg._after_phase("seeded") is None


# ================================================================ S10 (pure part): runtime restriction rules
CLEAN_FACTS = {"cu": "rt", "su": "rt", "search_path": "", "n_schemas": 0, "rolsuper": False, "rolbypassrls": False,
               "rolcreaterole": False, "rolcreatedb": False, "rolreplication": False, "member_of_privileged": False,
               "powerful": [], "db_create": False, "db_temp": True, "public_create": False, "owned_schemas": 0,
               "owned_relations": 0, "public_store_tables": []}


@pytest.mark.parametrize("empty_path", ["", '""'])
def test_s10_clean_facts_pass_with_only_the_temporary_privilege_warning(empty_path):
    problems, warnings = wsg.evaluate_runtime_facts({**CLEAN_FACTS, "search_path": empty_path})
    assert problems == () and len(warnings) == 1 and "TEMPORARY" in warnings[0]
    assert wsg.evaluate_runtime_facts({**CLEAN_FACTS, "db_temp": False}) == ((), ())


@pytest.mark.parametrize("change,needle", [
    ({"rolsuper": True}, "superuser"), ({"rolbypassrls": True}, "row security"),
    ({"rolcreaterole": True}, "create roles"), ({"rolcreatedb": True}, "create databases"),
    ({"rolreplication": True}, "replication"), ({"member_of_privileged": True}, "member of a privileged role"),
    ({"powerful": ["pg_write_all_data"]}, "pg_write_all_data"), ({"search_path": '"$user", public'}, "search_path"),
    ({"n_schemas": 1}, "search_path"), ({"search_path": "ws_not_created_yet"}, "search_path"),
    ({"db_create": True}, "create schemas"),
    ({"public_create": True}, "public schema"), ({"owned_schemas": 1}, "owns schemas"),
    ({"owned_relations": 2}, "owns tables"), ({"public_store_tables": ["parties"]}, "store tables in the public"),
    ({"cu": "other"}, "SET ROLE"),
])
def test_s10_each_capability_beyond_the_design_is_a_problem(change, needle):
    problems, _ = wsg.evaluate_runtime_facts({**CLEAN_FACTS, **change})
    assert len(problems) == 1 and needle in problems[0]


def test_s10_checks_refuse_a_non_runtime_engine_before_connecting(admin_engine):
    with pytest.raises(sq.WrongEngineRole):
        wsg.check_runtime_restrictions(admin_engine)


# ================================================================ S15: credential-safe errors
def test_s15_no_message_from_the_storage_layer_quotes_a_url_or_password(monkeypatch):
    def explode(*a, **kw):
        raise RuntimeError("connection to placeholder-not-a-secret@127.0.0.1 failed")
    monkeypatch.setattr(wsg, "create_engine", explode)
    with pytest.raises(wsg.StorageConfigError) as e:
        wsg.make_admin_engine(PG_PLACEHOLDER)
    assert "placeholder-not-a-secret" not in str(e.value) and "127.0.0.1" not in str(e.value)
    assert e.value.__suppress_context__
    s = None
    try:
        s = SqlStore.for_workspace(_FakeRuntimeEngine(), W)
        assert s.url is None and "placeholder" not in repr(vars(s))
    finally:
        if s:
            s.close()


def test_store_sql_does_not_import_workspace_storage():
    import ast
    import inspect as _inspect
    tree = ast.parse(_inspect.getsource(sq))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | \
        {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not any(m and "workspace_storage" in m for m in imported)
