"""Batch 5.2a P10 (part 1) and safety gates, NO database. OWNER: Tarang.

Test-only: the request-scoped workspace context of api/tests/workspace_poc.py (POC-OVERRIDE-9) with fake stores, the
TEST_POSTGRES_URL gate and the schema-name checks. Nothing connects anywhere; the URLs below are placeholders that are
only parsed. The PostgreSQL half of P10 is in test_pg_workspace_poc.py.
"""
from __future__ import annotations

import asyncio
import contextvars
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi import BackgroundTasks, Depends, FastAPI, Header
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.engine import make_url
from starlette.concurrency import run_in_threadpool

from api.tests import workspace_poc as poc


class FakeStore:
    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return f"FakeStore({self.name})"


STORES = {f"wsid_{k}": FakeStore(k) for k in "abcdefgh"}


def registry():
    def resolve(wid):
        if wid not in STORES:
            raise poc.UnknownWorkspace("no active workspace with that id")
        return STORES[wid]
    return poc.WorkspaceRegistry(resolve)


# ================================================================ fail closed, selection, reset
def test_no_workspace_selected_fails_closed():
    with pytest.raises(poc.WorkspaceContextMissing):
        poc.require_store()
    assert poc.current_workspace_id() is None


def test_selection_is_visible_inside_and_reset_after():
    reg = registry()
    with poc.use_workspace(reg, "wsid_a") as s:
        assert s is STORES["wsid_a"] and poc.require_store() is s and poc.current_workspace_id() == "wsid_a"
    with pytest.raises(poc.WorkspaceContextMissing):
        poc.require_store()


def test_context_is_reset_after_an_exception():
    reg = registry()
    with pytest.raises(ZeroDivisionError):
        with poc.use_workspace(reg, "wsid_a"):
            1 / 0
    with pytest.raises(poc.WorkspaceContextMissing):
        poc.require_store()
    with poc.use_workspace(reg, "wsid_b"):  # a later request selects cleanly
        assert poc.require_store() is STORES["wsid_b"]


def test_switching_inside_a_selected_context_is_refused_and_the_outer_selection_stands():
    reg = registry()
    with poc.use_workspace(reg, "wsid_a"):
        with pytest.raises(poc.WorkspaceContextConflict):
            with poc.use_workspace(reg, "wsid_b"):
                pass
        assert poc.require_store() is STORES["wsid_a"]


@pytest.mark.parametrize("wid", ["wsid_zzz", "", None, 42])
def test_an_unknown_workspace_leaves_no_context(wid):
    with pytest.raises(poc.UnknownWorkspace):
        with poc.use_workspace(registry(), wid):
            pass
    with pytest.raises(poc.WorkspaceContextMissing):
        poc.require_store()


# ================================================================ concurrency: threads, executors, asyncio
def test_concurrent_threads_each_see_only_their_own_workspace():
    reg, ids = registry(), sorted(STORES)
    barrier, seen, errors = threading.Barrier(len(ids)), {}, []

    def go(wid):
        try:
            with poc.use_workspace(reg, wid):
                barrier.wait(10)
                got = set()
                for _ in range(200):
                    got.add(poc.require_store().name)
                    time.sleep(random.random() / 2000)
                seen[wid] = got
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=go, args=(w,)) for w in ids]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert not errors
    assert seen == {w: {STORES[w].name} for w in ids}


def test_a_new_thread_does_not_inherit_the_selection_it_fails_closed():
    out = []
    with poc.use_workspace(registry(), "wsid_a"):
        t = threading.Thread(target=lambda: out.append(_try_require()))
        t.start()
        t.join(10)
    assert out == ["missing"]


def _try_require():
    try:
        return poc.require_store().name
    except poc.WorkspaceContextMissing:
        return "missing"


def test_a_plain_executor_does_not_propagate_but_copy_context_does():
    """Finding: concurrent.futures does not copy contextvars. Production must hand work to threads with
    contextvars.copy_context().run (or starlette run_in_threadpool / asyncio.to_thread), never a bare executor."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        with poc.use_workspace(registry(), "wsid_a"):
            plain = pool.submit(_try_require).result(10)
            copied = pool.submit(contextvars.copy_context().run, _try_require).result(10)
    assert (plain, copied) == ("missing", "a")


def test_asyncio_tasks_are_isolated_and_to_thread_and_run_in_threadpool_propagate():
    reg = registry()

    async def task(wid):
        with poc.use_workspace(reg, wid):
            names = set()
            for _ in range(50):
                await asyncio.sleep(0)
                names.add(poc.require_store().name)
            names.add(await asyncio.to_thread(_try_require))
            names.add(await run_in_threadpool(_try_require))
            return names

    async def main():
        return await asyncio.gather(*(task(w) for w in sorted(STORES)))
    results = asyncio.run(main())
    assert results == [{STORES[w].name} for w in sorted(STORES)]


# ================================================================ FastAPI: how a request selects its workspace
def _app_with_middleware(background_seen=None):
    app = FastAPI()

    @app.get("/sync")
    def sync_route():  # runs in the thread pool, like every UdyogSaathi route
        time.sleep(random.random() / 200)
        return {"store": poc.require_store().name}

    @app.get("/async")
    async def async_route():
        await asyncio.sleep(random.random() / 200)
        return {"store": poc.require_store().name}

    @app.get("/background")
    def with_background(tasks: BackgroundTasks):  # api/whatsapp.py's webhook uses BackgroundTasks
        tasks.add_task(lambda: background_seen.append(_try_require()))
        return {"ok": True}

    app.add_middleware(poc.WorkspaceMiddleware, reg=registry())
    return app


def test_middleware_selection_reaches_sync_and_async_routes_and_background_tasks():
    seen = []
    client = TestClient(_app_with_middleware(seen))
    assert client.get("/sync", headers={"x-poc-workspace": "wsid_a"}).json() == {"store": "a"}
    assert client.get("/async", headers={"x-poc-workspace": "wsid_b"}).json() == {"store": "b"}
    assert client.get("/background", headers={"x-poc-workspace": "wsid_c"}).status_code == 200
    assert seen == ["c"]


def test_a_request_without_a_workspace_fails_closed():
    client = TestClient(_app_with_middleware([]))
    with pytest.raises(poc.WorkspaceContextMissing):
        client.get("/sync")


def test_concurrent_requests_through_the_middleware_never_cross():
    app = _app_with_middleware([])

    async def main():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://poc.test") as c:
            ids = [sorted(STORES)[i % len(STORES)] for i in range(64)]
            paths = ["/sync" if i % 2 else "/async" for i in range(64)]
            rs = await asyncio.gather(*(c.get(p, headers={"x-poc-workspace": w}) for p, w in zip(paths, ids)))
            return ids, [r.json()["store"] for r in rs]
    ids, got = asyncio.run(main())
    assert got == [STORES[w].name for w in ids]


def test_an_async_yield_dependency_selection_reaches_a_sync_route():
    reg, app = registry(), FastAPI()

    async def workspace(x_poc_workspace: str = Header()):
        with poc.use_workspace(reg, x_poc_workspace):
            yield

    @app.get("/sync", dependencies=[Depends(workspace)])
    def sync_route():
        return {"store": poc.require_store().name}
    assert TestClient(app).get("/sync", headers={"x-poc-workspace": "wsid_d"}).json() == {"store": "d"}


def test_a_sync_dependency_cannot_select_the_workspace_and_the_route_fails_closed():
    """Finding: a plain (sync) FastAPI dependency runs in a thread-pool copy of the context, so a contextvar it sets is
    invisible to the route. Production must select the workspace in ASGI middleware or an async dependency."""
    reg, app = registry(), FastAPI()

    def workspace(x_poc_workspace: str = Header()):
        poc._current.set(poc.WorkspaceContext(x_poc_workspace, reg.store_for(x_poc_workspace)))

    @app.get("/sync", dependencies=[Depends(workspace)])
    def sync_route():
        return {"store": poc.require_store().name}
    with pytest.raises(poc.WorkspaceContextMissing):
        TestClient(app).get("/sync", headers={"x-poc-workspace": "wsid_e"})


# ================================================================ P9 (part): names only from the generator
@pytest.mark.parametrize("bad", ["public", "app", "ws_", "ws_0123456789abcde", "ws_0123456789abcdef0",
                                 "WS_0123456789abcdef", "ws_0123456789ABCDEF", "ws_0123456789abcdeg",
                                 'ws_0123456789abcdef"; DROP SCHEMA public CASCADE; --', "ws_0123456789abcdef\n",
                                 " ws_0123456789abcdef", "pg_catalog", "information_schema", None, 7])
def test_workspace_schema_names_must_come_from_the_generator(bad):
    with pytest.raises(poc.InvalidSchemaName):
        poc.checked_workspace_schema(bad)
    with pytest.raises(poc.InvalidSchemaName):
        poc.translate_map(bad)


def test_generated_names_pass_and_are_distinct():
    names = {poc.new_workspace_schema() for _ in range(500)}
    assert len(names) == 500 and all(poc.checked_workspace_schema(n) == n for n in names)
    assert poc.checked_control_schema(poc.new_control_schema()) and poc.checked_role(poc.new_role())


def test_the_translate_map_has_exactly_one_key_and_cannot_target_the_control_plane():
    s = poc.new_workspace_schema()
    assert poc.translate_map(s) == {None: s}
    with pytest.raises(poc.InvalidSchemaName):
        poc.translate_map(poc.new_control_schema())


# ================================================================ translate-map validation (SQLAlchemy "_none" alias)
# Regression for the Batch 5.2a PostgreSQL run: provisioning failed because SQLAlchemy writes {"_none": ws} into the
# connection's map when it renders a statement, and the harness compared maps with strict dict equality. Offline: the
# statements are compiled for the PostgreSQL dialect, nothing connects.
from contextlib import contextmanager  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from sqlalchemy import select  # noqa: E402
from sqlalchemy.dialects import postgresql  # noqa: E402

import api.store_sql as sq  # noqa: E402

WS_A, WS_B = "ws_" + "a" * 16, "ws_" + "b" * 16


def render(stmt, mapping):
    """Compile AND render the schema placeholders with `mapping`, as executing on a mapped connection does (both
    end in IdentifierPreparer._render_schema_translates, which writes its alias into `mapping`)."""
    return str(stmt.compile(dialect=postgresql.dialect(), schema_translate_map=mapping, render_schema_translate=True))


def test_root_cause_sqlalchemy_writes_its_none_alias_into_the_callers_map():
    """Documents the installed SQLAlchemy behaviour behind the failure (compiler._render_schema_translates)."""
    m = poc.translate_map(WS_A)
    sql = render(select(sq.parties.c.id), m)
    assert f"{WS_A}.parties" in sql
    assert m == {None: WS_A, poc.SQLALCHEMY_NONE_ALIAS: WS_A}, "SQLAlchemy no longer mutates the map; re-check"
    assert poc.mapped_workspace(m) == WS_A  # the harness accepts it now


def test_the_original_mapping_is_accepted():
    assert poc.mapped_workspace({None: WS_A}) == WS_A


def test_the_mapping_after_sqlalchemy_adds_its_alias_is_accepted():
    assert poc.mapped_workspace({None: WS_A, "_none": WS_A}) == WS_A


@pytest.mark.parametrize("mapping", [None, {}, "ws_" + "a" * 16, [(None, WS_A)], {"_none": WS_A},
                                     {"": WS_A}])
def test_a_missing_mapping_is_refused(mapping):
    with pytest.raises(poc.UnsafeTranslateMap):
        poc.mapped_workspace(mapping)


@pytest.mark.parametrize("target", ["public", "pg_catalog", None, "", "WS_" + "A" * 16, "ws_short",
                                    'ws_aaaaaaaaaaaaaaaa"; DROP SCHEMA public CASCADE; --'])
def test_a_mapping_to_anything_but_a_workspace_schema_is_refused(target):
    with pytest.raises(poc.UnsafeTranslateMap):
        poc.mapped_workspace({None: target})


def test_a_conflicting_internal_alias_is_refused():
    with pytest.raises(poc.UnsafeTranslateMap):
        poc.mapped_workspace({None: WS_A, "_none": WS_B})
    with pytest.raises(poc.UnsafeTranslateMap):
        poc.mapped_workspace({None: WS_A, "_none": None})


@pytest.mark.parametrize("extra", [
    {"poc_ctl_" + "c" * 16: WS_A},  # would redirect the control plane into a workspace
    {"public": WS_A},
    {WS_B: WS_A},  # would redirect another workspace's qualified tables
    {"_none": WS_A, "app": WS_A},
    {"_NONE": WS_A},
    {"none": WS_A},
])
def test_any_additional_mapping_is_refused(extra):
    with pytest.raises(poc.UnsafeTranslateMap):
        poc.mapped_workspace({None: WS_A, **extra})


class FakeConn:
    """Just enough of a SQLAlchemy Connection for the harness's checks; never touches a database."""

    def __init__(self, opts=None):
        self.engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
        self._opts = dict(opts or {})

    def execution_options(self, **kw):
        self._opts.update(kw)
        return self

    def get_execution_options(self):
        return self._opts

    @contextmanager
    def begin(self):
        yield self


class FakeEngine:
    def __init__(self):
        self.dialect = SimpleNamespace(name="postgresql")
        self.opened: list[FakeConn] = []

    @contextmanager
    def connect(self):
        c = FakeConn()
        self.opened.append(c)
        yield c


def test_caller_transaction_store_accepts_a_connection_whose_map_sqlalchemy_has_rendered_with():
    """The exact failing path: provision_workspace maps the connection, create_all renders (alias added), then
    _CallerTransactionStore checks the connection."""
    conn = FakeConn().execution_options(schema_translate_map=poc.translate_map(WS_A))
    render(select(sq.parties.c.id), conn.get_execution_options()["schema_translate_map"])
    assert conn.get_execution_options()["schema_translate_map"] == {None: WS_A, "_none": WS_A}
    bound = poc._CallerTransactionStore(conn, WS_A)
    with bound._write() as w:
        assert w is conn


@pytest.mark.parametrize("opts", [{}, {"schema_translate_map": None}, {"schema_translate_map": {None: WS_B}},
                                  {"schema_translate_map": {None: WS_A, "_none": WS_B}},
                                  {"schema_translate_map": {None: WS_A, "poc_ctl_" + "c" * 16: WS_A}}])
def test_caller_transaction_store_refuses_a_missing_wrong_or_widened_mapping(opts):
    with pytest.raises(poc.UnsafeTranslateMap):
        poc._CallerTransactionStore(FakeConn(opts), WS_A)


def test_every_connection_gets_its_own_map_and_stores_never_share_one():
    engine = FakeEngine()
    a, b = poc.WorkspaceSqlStore(engine, WS_A), poc.WorkspaceSqlStore(engine, WS_B)
    for use in (a._read, a._write, a._read, b._read, b._write):
        with use() as c:
            render(select(sq.parties.c.id), c.get_execution_options()["schema_translate_map"])  # alias added
    maps = [c.get_execution_options()["schema_translate_map"] for c in engine.opened]
    assert len({id(m) for m in maps}) == len(maps) == 5  # five connections, five distinct dicts
    assert [poc.mapped_workspace(m) for m in maps] == [WS_A, WS_A, WS_A, WS_B, WS_B]
    assert poc.translate_map(WS_A) == {None: WS_A}  # a new map is never one SQLAlchemy already rendered with
    assert engine.opened[3].get_execution_options().get("store_write") is None
    assert engine.opened[4].get_execution_options()["store_write"] is True


def test_concurrent_rendering_never_crosses_workspaces():
    engine, errors = FakeEngine(), []
    stores = [poc.WorkspaceSqlStore(engine, ws) for ws in (WS_A, WS_B)] * 4
    barrier = threading.Barrier(len(stores))

    def go(s):
        try:
            barrier.wait(10)
            for _ in range(50):
                with s._read() as c:
                    m = c.get_execution_options()["schema_translate_map"]
                    assert f"{s.schema}.parties" in render(select(sq.parties.c.id), m)
                    assert poc.connection_workspace(c) == s.schema
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=go, args=(s,)) for s in stores]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert not errors, [type(e).__name__ for e in errors]


# ================================================================ the TEST_POSTGRES_URL gate (parsing only)
GOOD = "postgresql+psycopg://udyog_poc:placeholder-not-a-secret@127.0.0.1:55432/udyog_poc"


def test_unset_means_opt_out_and_database_url_is_never_used():
    assert poc.poc_database_url({}) is None
    assert poc.poc_database_url({"DATABASE_URL": GOOD}) is None


@pytest.mark.parametrize("raw", [GOOD, GOOD.replace("127.0.0.1", "localhost"),
                                 GOOD.replace("postgresql+psycopg", "postgresql")])
def test_the_disposable_target_is_accepted_and_forced_to_psycopg(raw):
    u = poc.poc_database_url({"TEST_POSTGRES_URL": raw})
    assert (u.drivername, u.port, u.database, u.username) == ("postgresql+psycopg", 55432, "udyog_poc", "udyog_poc")
    assert u.host in {"127.0.0.1", "localhost"}


@pytest.mark.parametrize("raw", [
    GOOD.replace("127.0.0.1", "db.example.supabase.co"),
    GOOD.replace("127.0.0.1", "10.0.0.5"),
    GOOD.replace(":55432", ":5432"),
    GOOD.replace(":55432", ":6543"),
    GOOD.replace(":55432", ""),
    GOOD.replace("/udyog_poc", "/postgres"),
    GOOD.replace("udyog_poc:", "postgres:"),
    GOOD.replace("postgresql+psycopg", "postgresql+psycopg2"),
    GOOD.replace("postgresql+psycopg", "sqlite"),
    GOOD + "?host=db.example.supabase.co",
    GOOD + "?hostaddr=10.0.0.5",
    GOOD + "?port=5432",
    GOOD + "?service=prod",
    "not a url at all",
])
def test_every_other_target_is_refused_before_connecting_without_echoing_it(raw):
    with pytest.raises(poc.UnsafeTarget) as e:
        poc.poc_database_url({"TEST_POSTGRES_URL": raw})
    msg = str(e.value)
    assert "placeholder-not-a-secret" not in msg and "supabase" not in msg and "10.0.0.5" not in msg
    assert e.value.__cause__ is None and (e.value.__context__ is None or e.value.__suppress_context__)


def test_a_runtime_role_url_must_use_the_generated_role():
    role = poc.new_role()
    u = make_url(GOOD).set(username=role)
    poc.validate_poc_url(u, runtime_role=role)
    with pytest.raises(poc.UnsafeTarget):
        poc.validate_poc_url(make_url(GOOD), runtime_role=role)
    with pytest.raises(poc.InvalidSchemaName):
        poc.validate_poc_url(u.set(username="postgres"), runtime_role="postgres")


# =====================================================================================================================
# Batch 5.2b (additive): PgBouncer target gates, audit classifier, driver audit, hygiene rules, bounded threads and the
# static configuration file. Still NO connection: everything below is parsing or pure logic.
# =====================================================================================================================
import configparser  # noqa: E402
import types as _types  # noqa: E402

DIRECT = make_url(GOOD)


@pytest.mark.parametrize("env,expected", [({}, False), ({"TEST_PGBOUNCER_ENABLED": "1"}, True),
                                          ({"TEST_PGBOUNCER_ENABLED": " 1 "}, True),
                                          ({"TEST_PGBOUNCER_ENABLED": "true"}, False),
                                          ({"TEST_PGBOUNCER_ENABLED": "0"}, False),
                                          ({"TEST_PGBOUNCER_URL": "x"}, False)])
def test_pgbouncer_experiments_need_exactly_the_explicit_opt_in(env, expected):
    assert poc.pgbouncer_enabled(env) is expected


@pytest.mark.parametrize("alias", poc.POOLED_ALIASES)
def test_pooled_urls_are_derived_from_the_validated_direct_url_changing_only_port_and_database(alias):
    u = poc.pooled_url(DIRECT, alias)
    assert (u.drivername, u.host, u.port, u.database, u.username) == \
        ("postgresql+psycopg", "127.0.0.1", 56432, alias, "udyog_poc")
    assert u.password == DIRECT.password  # same credential; never a second secret entry
    assert "placeholder-not-a-secret" not in repr(u)  # SQLAlchemy masks it in repr
    c = poc.console_url(DIRECT)
    assert (c.port, c.database, c.username) == (56432, "pgbouncer", "udyog_poc")


@pytest.mark.parametrize("direct", [DIRECT.set(port=5432), DIRECT.set(host="db.example.supabase.co"),
                                    DIRECT.set(database="postgres"), DIRECT.set(username="postgres"),
                                    DIRECT.set(query={"host": "10.0.0.5"}), DIRECT.set(port=56432)])
def test_a_pooled_url_is_never_derived_from_an_unvalidated_direct_url(direct):
    with pytest.raises(poc.UnsafeTarget) as e:
        poc.pooled_url(direct, "udyog_poc")
    assert "placeholder-not-a-secret" not in str(e.value) and "supabase" not in str(e.value)
    with pytest.raises(poc.UnsafeTarget):
        poc.console_url(direct)


@pytest.mark.parametrize("alias", ["udyog_poc_x", "pgbouncer", "postgres", "", "UDYOG_POC", "udyog_poc;drop"])
def test_only_the_fixed_aliases_are_accepted(alias):
    with pytest.raises(poc.UnsafeTarget):
        poc.pooled_url(DIRECT, alias)


POOLED = poc.pooled_url(DIRECT, "udyog_poc")


@pytest.mark.parametrize("u,console", [
    (POOLED.set(port=55432), False), (POOLED.set(port=6432), False), (POOLED.set(port=6543), False),
    (POOLED.set(host="10.0.0.5"), False), (POOLED.set(host="db.example.supabase.co"), False),
    (POOLED.set(database="pgbouncer"), False), (POOLED.set(database="udyog_poc_x"), False),
    (POOLED.set(username="postgres"), False), (POOLED.set(query={"port": "5432"}), False),
    (POOLED.set(drivername="sqlite"), False),
    (POOLED, True), (POOLED.set(database="pgbouncer", port=55432), True),
    (POOLED.set(database="pgbouncer", username="pgbouncer"), True),
])
def test_pooled_and_console_validators_refuse_everything_else_without_echoing(u, console):
    with pytest.raises(poc.UnsafeTarget) as e:
        poc.validate_pooled_url(u, console=console)
    assert "placeholder-not-a-secret" not in str(e.value) and "10.0.0.5" not in str(e.value)


def test_make_pooled_engine_uses_the_production_settings_and_refuses_direct_targets(monkeypatch):
    captured = []
    monkeypatch.setattr(poc, "create_engine", lambda url, **kw: captured.append((url, kw)) or "engine")
    assert poc.make_pooled_engine(POOLED, pool_size=5) == "engine"
    url, kw = captured[-1]
    assert url.port == 56432 and kw["pool_pre_ping"] is True and kw["hide_parameters"] is True
    assert kw["connect_args"]["prepare_threshold"] is None and kw["pool_size"] == 5 and "poolclass" not in kw
    poc.make_pooled_engine(POOLED, nullpool=True)
    assert captured[-1][1]["poolclass"] is poc.NullPool
    with pytest.raises(ValueError):
        poc.make_pooled_engine(POOLED, nullpool=True, pool_size=1)
    for bad in (DIRECT, poc.console_url(DIRECT)):
        with pytest.raises(poc.UnsafeTarget):
            poc.make_pooled_engine(bad)
    assert len(captured) == 2  # nothing was created for a refused target


def test_raw_connections_refuse_prepared_statements_outside_the_hazard_alias_before_connecting(monkeypatch):
    monkeypatch.setattr(poc.psycopg, "connect", lambda **kw: pytest.fail("must not connect"))
    for alias in poc.POSITIVE_ALIASES:
        with pytest.raises(poc.UnsafePooledConnection):
            poc.raw_pooled_connection(poc.pooled_url(DIRECT, alias), prepare_threshold=0)
    with pytest.raises(poc.UnsafeTarget):
        poc.raw_pooled_connection(DIRECT)


def test_connection_failures_never_carry_the_driver_message(monkeypatch):
    def refuse(**kw):
        raise psycopg_error("FATAL: password authentication failed; placeholder-not-a-secret")
    monkeypatch.setattr(poc.psycopg, "connect", refuse)
    for call in (lambda: poc.raw_pooled_connection(POOLED), lambda: poc.console_rows(poc.console_url(DIRECT),
                                                                                      "SHOW POOLS")):
        with pytest.raises((poc.PooledConnectError, poc.ConsoleError)) as e:
            call()
        assert "placeholder-not-a-secret" not in str(e.value) and "password" not in str(e.value)
        assert e.value.__suppress_context__


def psycopg_error(msg):
    return poc.psycopg.OperationalError(msg)


@pytest.mark.parametrize("command", ["RELOAD", "SHUTDOWN", "PAUSE", "KILL udyog_poc", "SHOW FDS", "show pools",
                                     "SHOW POOLS; RELOAD", "SET default_pool_size = 9"])
def test_the_console_helper_sends_only_the_fixed_read_only_commands(command, monkeypatch):
    monkeypatch.setattr(poc.psycopg, "connect", lambda **kw: pytest.fail("must not connect"))
    with pytest.raises(ValueError):
        poc.console_rows(poc.console_url(DIRECT), command)


def test_the_driver_audit_accepts_only_prepare_threshold_none_and_autocommit_off():
    audit = poc.DriverSettingsAudit()
    ok = _types.SimpleNamespace(prepare_threshold=None, autocommit=False)
    audit._on_connect(ok, None)
    for bad in (_types.SimpleNamespace(prepare_threshold=0, autocommit=False),
                _types.SimpleNamespace(prepare_threshold=5, autocommit=False),
                _types.SimpleNamespace(prepare_threshold=None, autocommit=True),
                _types.SimpleNamespace(autocommit=False)):
        with pytest.raises(poc.UnsafePooledConnection):
            audit._on_connect(bad, None)
    assert audit.checked == 5 and len(audit.violations) == 4


ALLOWED_SQL = [
    "SELECT 1", "select * from parties where id = %(id)s FOR UPDATE", "BEGIN", "COMMIT", "ROLLBACK",
    "SET LOCAL statement_timeout = 5000", "set local role \"poc_rt_0123456789abcdef\"",
    "SET TRANSACTION ISOLATION LEVEL SERIALIZABLE", "SET CONSTRAINTS ALL DEFERRED",
    "SELECT set_config('application_name', %(t)s, true)", "SELECT set_config('search_path', '', TRUE)",
    "SELECT set_config('a', concat('x', ')', ','), true)", "SELECT pg_advisory_xact_lock(1)",
    "SELECT pg_try_advisory_xact_lock_shared(1, 2)", "SAVEPOINT sa_1", "RELEASE SAVEPOINT sa_1",
    "ROLLBACK TO SAVEPOINT sa_1", "SELECT 'SET search_path = x; DISCARD ALL'", "SHOW search_path",
    "DECLARE c CURSOR FOR SELECT 1", "CREATE SCHEMA \"ws_0123456789abcdef\"",
    "/* SET search_path = x */ SELECT 1", "-- PREPARE x\nSELECT 1", "SELECT $$ LISTEN x $$",
    "INSERT INTO owner_outbox (text) VALUES ('reset all; set role x')", "",
]
PROHIBITED_SQL = {
    "SET search_path = x": "session-level SET", "set search_path to default": "session-level SET",
    "SET SESSION search_path = x": "session-level SET", "SET ROLE poc": "session-level SET",
    "SET SESSION AUTHORIZATION poc": "session-level SET", "SET statement_timeout = 0": "session-level SET",
    "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY": "session-level SET",
    "RESET ALL": "RESET or DISCARD", "RESET search_path": "RESET or DISCARD", "DISCARD ALL": "RESET or DISCARD",
    "PREPARE p AS SELECT 1": "server-side prepared statement", "EXECUTE p": "server-side prepared statement",
    "DEALLOCATE ALL": "server-side prepared statement", "LISTEN ch": "LISTEN, UNLISTEN or LOAD",
    "UNLISTEN *": "LISTEN, UNLISTEN or LOAD", "LOAD 'auto_explain'": "LISTEN, UNLISTEN or LOAD",
    "DECLARE c CURSOR WITH HOLD FOR SELECT 1": "WITH HOLD cursor",
    "CREATE TEMP TABLE t (x int)": "temporary object", "CREATE TEMPORARY TABLE t (x int)": "temporary object",
    "CREATE GLOBAL TEMPORARY TABLE t (x int)": "temporary object", "CREATE LOCAL TEMP VIEW v AS SELECT 1":
    "temporary object", "SELECT 1 INTO TEMP t": "temporary object",
    "SELECT pg_advisory_lock(1)": "session advisory lock", "SELECT pg_try_advisory_lock(1)": "session advisory lock",
    "SELECT pg_advisory_lock_shared(1)": "session advisory lock", "SELECT pg_advisory_unlock_all()":
    "session advisory lock",
    "SELECT set_config('search_path', '', false)": "set_config not provably transaction-scoped",
    "SELECT set_config('a', 'b', 0)": "set_config not provably transaction-scoped",
    "SELECT set_config('a', 'b', %(local)s)": "set_config not provably transaction-scoped",
    "SELECT set_config('a', 'b', 'true')": "set_config not provably transaction-scoped",
    "SELECT set_config('a', 'b')": "set_config not provably transaction-scoped",
    "SELECT SET_CONFIG('a', 'b', FALSE)": "set_config not provably transaction-scoped",
    "SELECT 1; SET search_path = x": "session-level SET", "/* c */ SET search_path = x": "session-level SET",
    "-- c\nDISCARD ALL": "RESET or DISCARD", "  \n set   search_path = x": "session-level SET",
}


@pytest.mark.parametrize("sql", ALLOWED_SQL)
def test_the_audit_allows_transaction_scoped_and_ordinary_statements(sql):
    assert poc.classify_statement(sql) is None


@pytest.mark.parametrize("sql,reason", list(PROHIBITED_SQL.items()))
def test_the_audit_flags_session_state_and_pooler_unsafe_statements(sql, reason):
    assert poc.classify_statement(sql) == reason


def test_the_recorder_keeps_reasons_and_first_keywords_never_statement_text():
    rec = poc.StatementRecorder()
    rec.observe("SELECT 1")
    rec.observe("SET search_path = 'placeholder-not-a-secret'")
    rec.observe("SELECT set_config('x', 'placeholder-not-a-secret', false)")
    assert rec.count == 3
    assert rec.violations == [("session-level SET", "SET"), ("set_config not provably transaction-scoped", "SELECT")]
    assert "placeholder-not-a-secret" not in repr(rec.violations)


def _row(pid, **kw):
    return {"pid": pid, "search_path": '"$user", public', "cu": "udyog_poc", "su": "udyog_poc", "prepared": 0,
            "listening": 0, "has_temp_schema": False, "advisory": 0, "holdable": 0, "session_settings": [], **kw}


def test_hygiene_rules_pass_clean_backends_and_name_every_problem_without_values():
    clean = [_row(1), _row(2)]
    assert poc.hygiene_problems(clean, expected_search_path='"$user", public', expected_backends=2) == []
    dirty = [_row(1, search_path="placeholder_schema"), _row(2, cu="poc_rt_x"), _row(3, prepared=1),
             _row(4, listening=1), _row(5, has_temp_schema=True), _row(6, advisory=2), _row(7, holdable=1),
             _row(8, session_settings=["poc.hazard"])]
    problems = poc.hygiene_problems(dirty, expected_search_path='"$user", public', expected_backends=8)
    assert len(problems) == 8 and all(p.startswith(f"pid {i}:") for i, p in enumerate(problems, 1))
    assert "placeholder_schema" not in " ".join(problems)
    assert poc.hygiene_problems(clean, expected_search_path='"$user", public', expected_backends=3) == \
        ["expected 3 distinct backends, saw 2"]
    assert "application_name" in poc.PGBOUNCER_MANAGED_PARAMETERS and "search_path" not in \
        poc.PGBOUNCER_MANAGED_PARAMETERS


def test_bounded_race_returns_results_and_reports_errors_by_type_only():
    assert poc.bounded_race(4, lambda i: i * i, timeout=10) == [0, 1, 4, 9]

    def boom(i):
        if i == 1:
            raise RuntimeError("placeholder-not-a-secret")
        return i
    with pytest.raises(AssertionError) as e:
        poc.bounded_race(3, boom, timeout=10)
    assert "RuntimeError" in str(e.value) and "placeholder-not-a-secret" not in str(e.value)


def test_bounded_race_fails_when_a_worker_does_not_terminate_in_time():
    release = threading.Event()
    try:
        with pytest.raises(AssertionError) as e:
            poc.bounded_race(2, lambda i: release.wait(5) if i else None, timeout=0.5)
        assert "did not finish" in str(e.value)
    finally:
        release.set()


@pytest.mark.parametrize("pid", [0, -1, True, "123", None, 1.5])
def test_termination_is_refused_for_anything_but_a_backend_pid_before_touching_the_database(pid):
    with pytest.raises(poc.RefusedTermination):
        poc.terminate_verified_backend(None, poc.console_url(DIRECT), pid, alias="udyog_poc",
                                       states=frozenset({"idle"}))


def test_termination_is_refused_for_a_non_pooled_alias_before_touching_the_database():
    with pytest.raises(poc.RefusedTermination):
        poc.terminate_verified_backend(None, poc.console_url(DIRECT), 1234, alias="udyog_poc_x",
                                       states=frozenset({"idle"}))


def test_pool_rows_select_exactly_one_database_and_user():
    rows = [{"database": "udyog_poc", "user": "udyog_poc", "remote_pid": 1},
            {"database": "udyog_poc_single", "user": "udyog_poc", "remote_pid": 2},
            {"database": "pgbouncer", "user": "pgbouncer", "remote_pid": None},
            {"database": "udyog_poc", "user": "someone_else", "remote_pid": 3}]
    assert poc.pool_rows(rows, "udyog_poc") == rows[:1]
    assert poc.server_pids(lambda _cmd: rows, "udyog_poc_single") == [2]


def test_safe_error_reports_type_and_sqlstate_only():
    class Orig(Exception):
        sqlstate = "57P01"

    class Wrapped(Exception):
        orig = Orig("placeholder-not-a-secret")
    s = poc.safe_error(Wrapped("SELECT secret"))
    assert s == "Wrapped/Orig[57P01]"


# ---------------------------------------------------------------- static check of the PgBouncer configuration file
def _ini():
    cp = configparser.ConfigParser(interpolation=None)
    cp.read_string(poc.INI_PATH.read_text(encoding="utf-8"))
    return cp


def test_the_pgbouncer_config_is_transaction_mode_with_no_prepared_statements_reserve_or_admin_users():
    g = _ini()["pgbouncer"]
    expected = {"pool_mode": "transaction", "max_prepared_statements": "0", "reserve_pool_size": "0",
                "admin_users": "", "stats_users": "udyog_poc", "server_reset_query": "",
                "server_reset_query_always": "0", "default_pool_size": "4", "min_pool_size": "0",
                "auth_type": "scram-sha-256", "auth_file": "/etc/pgbouncer/userlist.txt", "listen_port": "6432",
                "unix_socket_dir": "", "query_wait_timeout": "30"}
    assert {k: g.get(k) for k in expected} == expected
    assert "auth_query" not in g and "auth_user" not in g


def test_every_alias_points_at_the_poc_container_with_its_pool_size_and_no_reserve():
    dbs = _ini()["databases"]
    assert set(dbs) == set(poc.POOLED_ALIASES)
    for alias in poc.POOLED_ALIASES:
        params = dict(kv.split("=", 1) for kv in dbs[alias].split())
        assert params == {"host": poc.UPSTREAM_HOST, "port": str(poc.UPSTREAM_PORT), "dbname": "udyog_poc",
                          "pool_size": str(poc.ALIAS_POOL_SIZE[alias]), "reserve_pool_size": "0",
                          "pool_mode": "transaction"}, alias


def test_the_console_helper_has_no_admin_command_probe():
    assert not hasattr(poc, "console_admin_command_refused")
    assert all(c.startswith("SHOW ") for c in poc.CONSOLE_COMMANDS)


# ---------------------------------------------------------------- corrective pass: hygiene sweep observation method
class _SweepResult:
    def __init__(self, row):
        self.row = row

    def mappings(self):
        return self

    def one(self):
        return self.row


class _SweepEngine:
    """Records every statement per fake connection and how many connections overlap."""

    def __init__(self):
        self.log, self.open, self.max_open, self.next_pid = [], 0, 0, 100

    def connect(self):
        eng = self
        eng.next_pid += 1
        pid = eng.next_pid

        class Conn:
            def __enter__(self):
                eng.open += 1
                eng.max_open = max(eng.max_open, eng.open)
                return self

            def __exit__(self, *exc):
                eng.open -= 1

            def begin(self):
                return contextlib.nullcontext()

            def execute(self, stmt, params=None):
                eng.log.append((pid, str(stmt), params))
                return _SweepResult(_row(pid))
        return Conn()


import contextlib  # noqa: E402


def test_the_sweep_observes_before_changing_anything_one_statement_per_overlapping_transaction():
    eng = _SweepEngine()
    rows = poc.backend_hygiene_sweep(eng, 4)
    assert [r["pid"] for r in rows] == [101, 102, 103, 104] and eng.max_open == 4  # all four held at once
    assert len(eng.log) == 4  # exactly one statement per transaction: the observation itself
    for _pid, sql, params in eng.log:
        assert sql == str(poc.HYGIENE_SQL)
        assert params == {"managed": list(poc.PGBOUNCER_MANAGED_PARAMETERS)}
    assert "SET " not in str(poc.HYGIENE_SQL).upper().replace("RESET", "") and \
        "SET_CONFIG" not in str(poc.HYGIENE_SQL).upper()
    assert "source = 'session'" in str(poc.HYGIENE_SQL)
    assert "statement_timeout" not in poc.PGBOUNCER_MANAGED_PARAMETERS  # a leaked one is still reported


def test_a_leaked_session_statement_timeout_is_reported_by_name():
    problems = poc.hygiene_problems([_row(7, session_settings=["statement_timeout"])],
                                    expected_search_path='"$user", public', expected_backends=1)
    assert problems == ["pid 7: session-level settings present: statement_timeout"]


# ---------------------------------------------------------------- corrective pass: setup failures are sanitized
import sqlalchemy.exc as _sa_exc  # noqa: E402

LEAKY_DRIVER_MESSAGE = ('connection to server at "127.0.0.1", port 56432 failed: FATAL: password authentication '
                        'failed for user "udyog_poc" placeholder-not-a-secret')


def _leaky_sqlalchemy_error():
    return _sa_exc.OperationalError("SELECT 'placeholder-not-a-secret'", {"p": "placeholder-not-a-secret"},
                                    poc.psycopg.OperationalError(LEAKY_DRIVER_MESSAGE))


def _assert_sanitized(err):
    msg = str(err)
    for leak in ("placeholder-not-a-secret", "127.0.0.1", "56432", "SELECT", "password", "FATAL"):
        assert leak not in msg, leak
    assert err.__suppress_context__ and err.__cause__ is None


def test_sanitized_setup_strips_sqlalchemy_connection_errors_and_keeps_harness_errors():
    with pytest.raises(poc.PooledSetupError) as e:
        with poc.sanitized_setup("probe"):
            raise _leaky_sqlalchemy_error()
    _assert_sanitized(e.value)
    assert str(e.value) == "probe failed (OperationalError/OperationalError)"
    with pytest.raises(poc.UnsafeTarget):  # value-free harness messages pass through unchanged
        with poc.sanitized_setup("probe"):
            raise poc.UnsafeTarget("pooled alias udyog_poc does not reach the verified direct database")


SETUP_ENV = {"TEST_POSTGRES_URL": GOOD, "TEST_PGBOUNCER_ENABLED": "1"}


class _FakeAdmin:
    def dispose(self):
        pass


class _FakeTracker:
    instances: list = []

    def __init__(self, engine):
        self.dropped = False
        _FakeTracker.instances.append(self)

    def create_control(self):
        return poc.control_plane(poc.new_control_schema())

    def drop_all(self):
        self.dropped = True
        return []


@pytest.fixture
def fake_setup(monkeypatch):
    _FakeTracker.instances.clear()
    admin = _FakeAdmin()
    monkeypatch.setattr(poc, "make_shared_engine", lambda *a, **kw: admin)
    monkeypatch.setattr(poc, "PooledTracker", _FakeTracker)
    monkeypatch.setattr(poc, "write_identity_token", lambda engine, cp: "identity_x")
    monkeypatch.setattr(poc.psycopg, "connect", lambda **kw: pytest.fail("must not connect"))
    return admin


def test_a_failing_alias_identity_probe_is_sanitized_and_direct_cleanup_still_runs(fake_setup, monkeypatch):
    monkeypatch.setattr(poc, "direct_preflight", lambda engine: '"$user", public')

    def read_identity(engine, cp, token):
        if engine is fake_setup:
            return ("udyog_poc", "udyog_poc", "start", True)
        raise _leaky_sqlalchemy_error()  # the pooled probe's connect fails
    monkeypatch.setattr(poc, "read_identity", read_identity)
    with pytest.raises(poc.PooledSetupError) as e:
        with poc.pooled_environment({}, env=SETUP_ENV):
            pytest.fail("must not yield")
    _assert_sanitized(e.value)
    assert "identity probe of pooled alias udyog_poc" in str(e.value)
    assert _FakeTracker.instances[0].dropped  # the verified direct database is still cleaned up


def test_a_failing_direct_preflight_is_sanitized_and_nothing_is_dropped(fake_setup, monkeypatch):
    def preflight(engine):
        raise _leaky_sqlalchemy_error()
    monkeypatch.setattr(poc, "direct_preflight", preflight)
    with pytest.raises(poc.PooledSetupError) as e:
        with poc.pooled_environment({}, env=SETUP_ENV):
            pytest.fail("must not yield")
    _assert_sanitized(e.value)
    assert "direct preflight" in str(e.value)
    assert not _FakeTracker.instances[0].dropped  # an unverified target is never cleaned up


def test_an_alias_reaching_a_different_database_is_refused_with_a_value_free_message(fake_setup, monkeypatch):
    monkeypatch.setattr(poc, "direct_preflight", lambda engine: '"$user", public')
    monkeypatch.setattr(poc, "read_identity", lambda engine, cp, token: ("udyog_poc", "udyog_poc", "start", True)
                        if engine is fake_setup else ("other_db", "udyog_poc", "start", False))
    with pytest.raises(poc.UnsafeTarget) as e:
        with poc.pooled_environment({}, env=SETUP_ENV):
            pytest.fail("must not yield")
    assert "database" in str(e.value) and "identity token" in str(e.value) and "other_db" not in str(e.value)
    assert _FakeTracker.instances[0].dropped


# ---------------------------------------------------------------- corrective pass: no cleanup under a live worker
class _RecordingEngine:
    def __init__(self):
        self.statements = []

    @contextlib.contextmanager
    def begin(self):
        eng = self

        class Conn:
            def execute(self, stmt, params=None):
                eng.statements.append(str(stmt))
        yield Conn()


def test_a_timed_out_worker_stays_registered_and_cleanup_waits_or_refuses_instead_of_racing_it():
    release = threading.Event()
    eng = _RecordingEngine()
    tracker = poc.PooledTracker(eng, quiesce_timeout=0.2)
    name = poc.new_workspace_schema()
    tracker.schemas.add(name)
    try:
        with pytest.raises(AssertionError):
            poc.bounded_race(1, lambda i: release.wait(10), timeout=0.3)
        assert any(t.name == "poc-race-0" for t in poc.live_workers())
        with pytest.raises(poc.RefusedCleanup):
            tracker.drop_schema(name)
        failed = tracker.drop_all()
        assert len(failed) == 1 and failed[0].startswith("cleanup deferred") and name in failed[0]
        assert eng.statements == []  # nothing was dropped under the live worker
    finally:
        release.set()
    assert poc.quiesce_workers(5) == 0
    tracker.drop_schema(name)
    assert eng.statements == ["SET LOCAL lock_timeout = '15s'", f'DROP SCHEMA IF EXISTS "{name}" CASCADE']


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")  # the error is deliberate
def test_registered_workers_deregister_on_return_and_on_error():
    t1 = poc.start_worker(lambda: None, name="poc-ok")
    t2 = poc.start_worker(lambda: 1 / 0, name="poc-err")
    t1.join(5)
    t2.join(5)
    assert t1 not in poc.live_workers() and t2 not in poc.live_workers()
    assert poc.quiesce_workers(1) == 0


def test_the_pgbouncer_config_holds_no_secret_and_records_the_verified_digest():
    raw = poc.INI_PATH.read_text(encoding="utf-8")
    low = raw.lower()
    assert "scram-sha-256$" not in low and "password" not in low and "md5" not in low
    assert poc.PGBOUNCER_IMAGE_DIGEST in raw and "v1.26.1-p0" in raw
    assert "--entrypoint /usr/bin/pgbouncer" in raw


# ---------------------------------------------------------------- 5.3c.4: busy probes and cleanup safeguards
GATE_S = 30.0


@pytest.fixture
def probes():
    """register(name, probe) for this test only; every probe it registered is unregistered at teardown, and no
    probe may be left over from before."""
    assert poc.registered_probe_names() == [] and poc.unresolved_releases() == {}
    assert poc.unresolved_disposals() == []
    tokens = []

    def register(name, probe):
        tokens.append(poc.register_busy_probe(name, probe))
        return tokens[-1]
    try:
        yield register
    finally:
        for t in tokens:
            poc.unregister_busy_probe(t)
            poc._UNRESOLVED_RELEASES.pop(t, None)  # a failure path this test produced on purpose
    assert poc.registered_probe_names() == []
    assert poc.unresolved_disposals() == []  # every test resolves the disposals it refused


class _Busy:
    """A probe with `n` operations until released; records each timeout it was given."""

    def __init__(self, n=1):
        self.n, self.timeouts, self.release = n, [], threading.Event()

    def __call__(self, timeout):
        self.timeouts.append(timeout)
        return 0 if self.release.wait(timeout) else self.n


def test_quiesce_uses_one_deadline_for_threads_and_every_probe(probes):
    a, b = _Busy(2), _Busy(1)
    probes("first", a)
    probes("second", b)
    started = time.monotonic()
    assert poc.quiesce_workers(0.3) == 3  # 2 + 1 tracked operations still active, no live thread
    elapsed = time.monotonic() - started
    assert a.timeouts[0] <= 0.3 and b.timeouts[0] < 0.1  # the second probe got what was LEFT of the one deadline
    assert elapsed < 0.3 + 0.25
    assert poc.busy_probes() == ["first", "second"] and poc.live_workers() == []  # threads only, as before
    a.release.set()
    b.release.set()
    assert poc.quiesce_workers(1) == 0 and poc.busy_probes() == []


@pytest.mark.parametrize("answer", [RuntimeError("probe failed"), None, True, False, -1, "0", 1.0])
def test_a_failing_or_nonsensical_probe_is_busy_never_quiet(probes, answer):
    def probe(_timeout):
        if isinstance(answer, BaseException):
            raise answer
        return answer
    probes("odd", probe)
    assert poc.quiesce_workers(0.05) == 1 and poc.busy_probes() == ["odd"]


def test_quiesce_without_probes_keeps_its_thread_only_behaviour(probes):
    release = threading.Event()
    t = poc.start_worker(lambda: release.wait(GATE_S), name="poc53c4-thread")
    try:
        assert poc.quiesce_workers(0.05) == 1 and t in poc.live_workers() and poc.busy_probes() == []
    finally:
        release.set()
    assert poc.quiesce_workers(GATE_S) == 0


def test_tracked_drops_refuse_and_defer_while_a_probe_is_busy(probes):
    busy = _Busy()
    probes("hosted-resolution", busy)
    eng = _RecordingEngine()
    tracker = poc.PooledTracker(eng, quiesce_timeout=0.05)
    name = poc.new_workspace_schema()
    tracker.schemas.add(name)
    with pytest.raises(poc.RefusedCleanup, match="hosted-resolution"):
        tracker.drop_schema(name)
    failed = tracker.drop_all()
    assert len(failed) == 1 and failed[0].startswith("cleanup deferred") and "hosted-resolution" in failed[0]
    assert eng.statements == [] and name in tracker.schemas
    busy.release.set()
    tracker.drop_schema(name)
    assert eng.statements == ["SET LOCAL lock_timeout = '15s'", f'DROP SCHEMA IF EXISTS "{name}" CASCADE']


class _DisposableEngine:
    def __init__(self):
        self.disposed = 0

    def dispose(self):
        self.disposed += 1


def test_engine_disposal_is_refused_while_a_probe_is_busy_then_allowed(probes, monkeypatch):
    monkeypatch.setattr(poc, "DISPOSAL_QUIESCE_S", 0.05)
    busy = _Busy()
    probes("request-workers", busy)
    e = _DisposableEngine()
    poc.guard_engine_disposal({"runtime": e})
    poc.guard_engine_disposal({"runtime": e})  # idempotent
    before = len(poc.DISPOSAL_DEFERRED)
    with pytest.raises(poc.DisposalRefused, match="NOT disposed"):  # never a silent None, as a real dispose returns
        e.dispose()
    assert e.disposed == 0 and poc.DISPOSAL_DEFERRED[before:] == [("runtime", [], ["request-workers"])]
    assert poc.unresolved_disposals() == ["runtime"] and poc.disposal_unresolved(e)
    busy.release.set()
    assert e.dispose() is None  # the retry: the original dispose() runs and the refusal is resolved
    assert e.disposed == 1 and poc.unresolved_disposals() == []


def test_the_operation_tracker_counts_a_natively_abandoned_anyio_worker_until_it_really_ends(probes):
    """Real AnyIO run_in_threadpool: after a NATIVE cancellation the awaiting task is gone but the function keeps
    running in its worker; the tracker keeps counting it (busy probe) until the function has returned."""
    ops = poc.OperationTracker("request-workers")
    probes(ops.name, ops.wait_idle)
    inside, release, finished = threading.Event(), threading.Event(), threading.Event()
    tracked = ops.threadpool(run_in_threadpool)

    def work():
        inside.set()
        release.wait(GATE_S)
        finished.set()

    async def go():
        task = asyncio.create_task(tracked(work))
        assert await asyncio.to_thread(inside.wait, GATE_S)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    try:
        asyncio.run(go())
        assert not finished.is_set() and ops.active() == 1 and poc.quiesce_workers(0.05) == 1
    finally:
        release.set()
    assert ops.wait_idle(GATE_S) == 0 and finished.is_set() and poc.quiesce_workers(1) == 0


def test_the_operation_tracker_ends_an_operation_cancelled_before_it_started(probes):
    ops = poc.OperationTracker("request-workers")
    probes(ops.name, ops.wait_idle)
    ran = []
    tracked = ops.threadpool(run_in_threadpool)

    async def go():
        import anyio
        anyio.to_thread.current_default_thread_limiter().total_tokens = 1
        hold, inside = threading.Event(), threading.Event()
        blocker = asyncio.create_task(run_in_threadpool(lambda: (inside.set(), hold.wait(GATE_S))))
        try:
            assert await asyncio.to_thread(inside.wait, GATE_S)
            task = asyncio.create_task(tracked(lambda: ran.append(1)))
            for _ in range(20):
                await asyncio.sleep(0)
            assert ops.active() == 1
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert ops.active() == 0  # never started: ended at once, not left counted forever
        finally:
            hold.set()
        await asyncio.wait_for(blocker, GATE_S)
        await run_in_threadpool(lambda: None)
    asyncio.run(go())
    assert ran == [] and ops.active() == 0


def test_the_operation_tracker_counts_executor_jobs_until_they_finish_or_are_cancelled(probes):
    ops = poc.OperationTracker("executor")
    probes(ops.name, ops.wait_idle)
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as ex:
        try:
            first = ops.submit(ex, lambda: release.wait(GATE_S))
            queued = ops.submit(ex, lambda: pytest.fail("a cancelled job must not run"))
            assert ops.active() == 2 and queued.cancel()
            assert ops.active() == 1 and ops.wait_idle(0.05) == 1
        finally:
            release.set()
        assert first.result(GATE_S) is True
    assert ops.wait_idle(GATE_S) == 0


class _Runtime:
    """HostedRuntime's release surface: close(timeout) -> bool, drain(timeout) -> int, owner_state."""

    def __init__(self, close_result, in_flight=0, fail=None, state="open"):
        self.close_result, self.in_flight, self.fail, self.closes = close_result, in_flight, fail, 0
        self.owner_state = state

    def close(self, timeout):
        self.closes += 1
        if self.fail:
            self.owner_state = "failed"
            raise self.fail
        return self.close_result

    def drain(self, timeout):
        return self.in_flight


@pytest.mark.parametrize("rt, status", [
    (_Runtime(True, state="closed"), poc.RELEASED),
    (_Runtime(False, in_flight=1), poc.OUTSTANDING),   # drain timed out: resource-accessing work still running
    (_Runtime(False, state="closing"), poc.DEFERRED),  # none in flight; another close() still disposing the owner
    (_Runtime(None), poc.DEFERRED),                    # anything but True is not a successful close
    (_Runtime(True, fail=RuntimeError("dispose")), poc.OWNER_FAILED),  # an owner close failure is never a release
    (_Runtime(False, state="failed"), poc.OWNER_FAILED),  # a LATER call after that failure: still not a release
])
def test_a_hosted_runtime_release_distinguishes_outstanding_deferred_failed_and_released(probes, rt, status):
    token = probes("hosted-runtime", rt.drain)
    out = poc.release_hosted_runtime(token, rt, 0.05)
    assert out.status == status and bool(out) is (status == poc.RELEASED) and rt.closes == 1
    assert poc.registered_probe_names() == ([] if status == poc.RELEASED else ["hosted-runtime"])
    assert poc.unresolved_releases() == ({} if status == poc.RELEASED else {"hosted-runtime": status})
    # only outstanding work makes the probe busy: a deferred or failed release never blocks quiescence by itself
    assert poc.busy_probes() == (["hosted-runtime"] if status == poc.OUTSTANDING else [])


def test_a_real_hosted_runtime_probe_is_kept_while_a_resolution_runs_and_released_after(probes, monkeypatch):
    import api.workspace_context as wc
    from api.tests.test_workspace_context import DictDirectory, MemoryStores, member_ref, record, SCHEMA_A
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    entered, release = threading.Event(), threading.Event()

    class Blocking:
        def resolve(self, request):
            entered.set()
            release.wait(GATE_S)
            return member_ref("wsA")
    rt = wc.HostedRuntime(membership=Blocking(), directory=DictDirectory({"wsA": record("wsA", SCHEMA_A, "")}),
                          stores=MemoryStores({"wsA": FakeStore("a")}))
    token = probes("hosted-runtime", rt.drain)
    outcome = []

    def resolve():
        try:
            outcome.append(rt.open_scope(wc.HostedRequest("GET", "/x", ())))
        except wc.HostedModeUnavailable as e:  # closing began during the resolution: no scope is handed out
            outcome.append(e)
    t = threading.Thread(target=resolve, daemon=True)
    t.start()
    try:
        assert entered.wait(GATE_S)
        out = poc.release_hosted_runtime(token, rt, 0.05)
        assert not out and out.status == poc.OUTSTANDING and out.in_flight == 1
        assert poc.busy_probes() == ["hosted-runtime"] and poc.quiesce_workers(0.05) == 1
        assert poc.unresolved_releases() == {"hosted-runtime": poc.OUTSTANDING}
    finally:
        release.set()
    t.join(GATE_S)
    assert len(outcome) == 1 and isinstance(outcome[0], wc.HostedModeUnavailable)
    # the retry after the resolution has ended normally: confirmed close, probe unregistered, record cleared
    out = poc.release_hosted_runtime(token, rt, GATE_S)
    assert out and out.status == poc.RELEASED and rt.owner_state == "closed"
    assert poc.registered_probe_names() == [] and poc.unresolved_releases() == {}


def test_a_refused_disposal_fails_the_real_owner_through_the_hosted_lifespan_and_is_retried_once_idle(probes,
                                                                                                     monkeypatch):
    """The production ownership surface: hosted_lifespan -> HostedRuntime.close() -> SharedEngines.close() on two real
    (never connecting) SQLAlchemy engines, both guarded, while a tracked route operation is still active."""
    import api.workspace_context as wc
    import api.workspace_storage as wsg
    from api.tests.test_workspace_context import PG_PLACEHOLDER, _never_connect, make_runtime
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    monkeypatch.setattr(poc, "DISPOSAL_QUIESCE_S", 0.05)
    rt_e = _never_connect(wsg.make_runtime_engine(PG_PLACEHOLDER))
    ad_e = _never_connect(wsg.make_admin_engine(PG_PLACEHOLDER))
    disposed = []
    for n, e in (("runtime", rt_e), ("admin", ad_e)):
        event.listen(e, "engine_disposed", lambda _e, n=n: disposed.append(n))
    poc.guard_engine_disposal({"poc-runtime": rt_e, "poc-admin": ad_e})
    h = make_runtime()
    runtime = wc.HostedRuntime(membership=h.membership, directory=h.directory, stores=h.stores,
                               owner=wsg.SharedEngines(rt_e, ad_e))
    token = probes("hosted-runtime", runtime.drain)
    route = _Busy()
    probes("request-workers", route)

    async def serve():
        async with wc.hosted_lifespan(FastAPI(), lambda: runtime):
            pass
    try:
        with pytest.raises(wsg.StorageConfigError, match="DisposalRefused"):  # unexpected here: surfaces, typed
            asyncio.run(serve())
        # refused disposal is NOT a closed owner
        assert disposed == [] and runtime.owner_closed is False and runtime.owner_state == "failed"
        assert runtime.close(0) is False and poc.unresolved_disposals() == ["poc-admin", "poc-runtime"]
        out = poc.release_hosted_runtime(token, runtime, 0.05)  # the failure happened in the lifespan, not here
        assert not out and out.status == poc.OWNER_FAILED and out.in_flight == 0
        assert poc.unresolved_releases() == {"hosted-runtime": poc.OWNER_FAILED}
        route.release.set()  # the route operation ends normally
        tracker = poc.PooledTracker(_RecordingEngine(), quiesce_timeout=0.05)
        name = poc.new_workspace_schema()
        tracker.schemas.add(name)
        with pytest.raises(poc.RefusedCleanup, match="disposal unresolved"):  # quiet now, still no silent drop
            tracker.drop_schema(name)
        assert tracker.engine.statements == []
        # no self-deadlock: the failed runtime's own probe is still registered but counts no work
        assert poc.quiesce_workers(0.05) == 0 and poc.busy_probes() == []
        assert "hosted-runtime" in poc.registered_probe_names()
        rt_e.dispose()  # the retry once idle: real disposal, refusal records cleared
        ad_e.dispose()
        assert disposed == ["runtime", "admin"] and poc.unresolved_disposals() == []
        tracker.drop_schema(name)
        assert tracker.engine.statements[-1] == f'DROP SCHEMA IF EXISTS "{name}" CASCADE'
        assert not poc.release_hosted_runtime(token, runtime, 0.05) and runtime.owner_closed is False  # stays failed
    finally:
        route.release.set()
        for e in (rt_e, ad_e):
            if poc.disposal_unresolved(e):
                e.dispose()


def test_a_sealed_tracker_refuses_new_operations_and_keeps_counting_running_ones(probes):
    ops = poc.OperationTracker("request-workers")
    probes(ops.name, ops.wait_idle)
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as ex:
        try:
            running = ops.submit(ex, lambda: release.wait(GATE_S))
            ops.seal()
            with pytest.raises(poc.TrackerSealed):
                ops.submit(ex, lambda: pytest.fail("must never start"))
            with pytest.raises(poc.TrackerSealed):
                asyncio.run(ops.threadpool(run_in_threadpool)(lambda: pytest.fail("must never start")))
            assert ops.active() == 1 and poc.quiesce_workers(0.05) == 1  # the running one is still counted
        finally:
            release.set()
        assert running.result(GATE_S) is True
    assert ops.wait_idle(GATE_S) == 0
    ops.unseal()
    assert asyncio.run(ops.threadpool(run_in_threadpool)(lambda: 7)) == 7 and ops.active() == 0
