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
