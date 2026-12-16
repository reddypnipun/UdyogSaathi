"""Batch 5.3b: request-scoped storage and the hosted security boundary. DATABASE-FREE. OWNER: Tarang.

System under test: the production api.workspace_context (mode, gate, middleware, scope, HostedRuntime,
SqlStoreResolver), api.deps.get_store / process_event / require_agent / get_llm, api.main (lifespan, middleware order,
error handlers, every real route) and the hosted guards in api.whatsapp, api.manual and api.assisted.
Test doubles, and only these: a token -> workspace MembershipResolver standing in for 5.4 authentication, a dict
WorkspaceDirectory, an in-memory StoreResolver (seeded InMemoryStores; no database), and placeholder PostgreSQL engines
that are never connected. No provider, database or server is used. Real PostgreSQL / PgBouncer integration is 5.3c.
"""
from __future__ import annotations

import asyncio
import contextvars
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from types import SimpleNamespace

import anyio
import httpx
import pytest
from fastapi import BackgroundTasks, FastAPI
from fastapi.concurrency import run_in_threadpool
from fastapi.testclient import TestClient
from sqlalchemy import event

import api.workspace_context as wc
from api import assisted, deps, manual, whatsapp
from api import main
from api.store_sql import ADMIN_ENGINE, InvalidWorkspaceSchema, SchemaMismatchError, SqlStore, WorkspaceSchema
from shared.models import AgentEvent, AgentRun, Enquiry, EventKind

OWNER_A, OWNER_B, GLOBAL_OWNER = "910000001111", "910000002222", "910000009999"
SCHEMA_A, SCHEMA_B = WorkspaceSchema("ws_aaaaaaaaaaaaaaaa"), WorkspaceSchema("ws_bbbbbbbbbbbbbbbb")
PG_PLACEHOLDER = "postgresql://rt:placeholder-not-a-secret@127.0.0.1:1/nowhere"


@pytest.fixture(autouse=True)
def _local_by_default(monkeypatch):
    """Every test starts in local mode with no workspace context, no hosted runtime and no local store."""
    monkeypatch.delenv(wc.MODE_ENV, raising=False)
    assert wc.HOSTED_ACTIVATION_ENABLED is False  # never left open by a previous test
    assert wc.current_scope() is None
    wc.deactivate_hosted(main.app)
    yield
    wc.deactivate_hosted(main.app)
    deps.close_store()


# ================================================================ test doubles (5.4/5.5 stand-ins)
def member_ref(wid, role=wc.OWNER):
    """What a 5.4 membership resolver returns: the workspace plus the authenticated principal that is its member."""
    return wc.WorkspaceRef(wid, principal=wc.Principal(user_id=f"usr_{wid}", username=f"user-{wid.lower()}",
                                                       workspace_id=wid, role=role, selected_workspace_id=wid))


class TokenMembership:
    """Stand-in for 5.4 authentication: 'Authorization: Bearer <token>' -> the workspace that principal belongs to
    (as an owner principal of it). It never reads a workspace id from the request."""

    def __init__(self, tokens):
        self.tokens, self.calls = dict(tokens), 0

    def resolve(self, request):
        self.calls += 1
        for k, v in request.headers:
            if k == b"authorization" and v.startswith(b"Bearer "):
                wid = self.tokens.get(v[7:].decode("latin-1"))
                return member_ref(wid) if wid else None
        return None


class DictDirectory:
    def __init__(self, records):
        self.records, self.lookups = dict(records), []

    def lookup(self, workspace_id):
        self.lookups.append(workspace_id)
        return self.records.get(workspace_id)


class MemoryStores:
    """Returns the existing store for a trusted record; never creates, provisions or seeds anything."""

    def __init__(self, stores):
        self.stores, self.calls = dict(stores), []

    def store_for(self, record):
        self.calls.append(record.workspace_id)
        return self.stores[record.workspace_id]


def seeded(owner_phone: str):
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("OWNER_PHONE", owner_phone)
        return deps._seeded_store()


def record(wid, schema, owner, unit="Unit " + "x", state=wc.ACTIVE):
    return wc.WorkspaceRecord(wid, schema, wc.WorkspaceConfig(owner_phone=owner, unit_name=unit), state)


def make_runtime(stores=None, records=None, tokens=None):
    a, b = seeded(OWNER_A), seeded(OWNER_B)
    for s, tag in ((a, "A"), (b, "B")):  # identical ids, different content
        s.outbox_owner(f"hello from {tag}", "run_same")
        s.add_enquiry(Enquiry(id="enq_same", buyer_id=None, product=f"bracket {tag}", qty=10, place="Pune",
                              freight_payer="buyer", created_at=datetime(2026, 12, 1)))
        s.save_run(AgentRun(id="run_same", event_id=f"ev_{tag}", status="done", started_at=datetime(2026, 12, 1)))
    mem = MemoryStores(stores or {"wsA": a, "wsB": b})
    directory = DictDirectory(records or {"wsA": record("wsA", SCHEMA_A, OWNER_A, "Alpha Fab"),
                                          "wsB": record("wsB", SCHEMA_B, OWNER_B, "Beta Fab")})
    membership = TokenMembership(tokens or {"token-a": "wsA", "token-b": "wsB"})
    return SimpleNamespace(runtime=wc.HostedRuntime(membership=membership, directory=directory, stores=mem),
                           stores=mem, directory=directory, membership=membership, a=a, b=b)


A = {"Authorization": "Bearer token-a"}
B = {"Authorization": "Bearer token-b"}


@pytest.fixture
def hosted(monkeypatch):
    """The REAL api.main app in hosted mode with an isolated test runtime (normal startup is never used: it refuses).
    The gate is opened only for this test; OWNER_PHONE is set to a global number hosted code must never use."""
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setenv("OWNER_PHONE", GLOBAL_OWNER)
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    h = make_runtime()
    wc.activate_hosted(main.app, h.runtime)
    h.client = TestClient(main.app, raise_server_exceptions=False)  # no lifespan: the hosted lifespan is refused
    try:
        yield h
    finally:
        wc.deactivate_hosted(main.app)
        h.runtime.close()


# ================================================================ C1: default local behaviour
def test_c1_only_an_unset_variable_or_exactly_local_means_local():
    assert wc.execution_mode({}) is wc.ExecutionMode.LOCAL
    assert wc.execution_mode({"OTHER": "hosted"}) is wc.ExecutionMode.LOCAL
    assert wc.execution_mode({wc.MODE_ENV: "local"}) is wc.ExecutionMode.LOCAL
    assert wc.execution_mode({wc.MODE_ENV: "hosted"}) is wc.ExecutionMode.HOSTED  # still behind the closed gate


INVALID_MODES = ["", " ", "  ", "\t", "\n", " local ", "local ", " hosted", "hosted\n", "Hosted", "HOSTED", "Local",
                 "remote", "1", "0", "true", "none", "local,hosted", "hosted!", "ws_aaaaaaaaaaaaaaaa"]


@pytest.mark.parametrize("raw", INVALID_MODES, ids=[repr(v) for v in INVALID_MODES])
def test_c1_empty_blank_or_any_other_mode_fails_explicitly_without_echoing_it(raw):
    with pytest.raises(wc.InvalidExecutionMode) as e:
        wc.execution_mode({wc.MODE_ENV: raw})
    assert str(e.value) == f"{wc.MODE_ENV} must be unset, 'local' or 'hosted'; the server refuses to guess"


@pytest.mark.parametrize("raw", ["", "   "], ids=["empty", "blank"])
def test_c1_an_explicitly_empty_mode_refuses_startup_requests_and_store_access(monkeypatch, raw):
    monkeypatch.setenv(wc.MODE_ENV, raw)
    with pytest.raises(wc.InvalidExecutionMode):
        with TestClient(main.app):
            pass
    r = TestClient(main.app, raise_server_exceptions=False).get("/parties")
    assert r.status_code == 500 and r.json() == {"detail": wc.MISCONFIGURED}
    with pytest.raises(wc.InvalidExecutionMode):
        deps.get_store()
    assert deps._store is None  # never silently fell back to the local store


def test_c1_local_get_store_is_still_the_process_singleton():
    s1, s2 = deps.get_store(), deps.get_store()
    assert s1 is s2 and type(s1).__name__ == "InMemoryStore" and deps._store is s1


def test_c1_local_startup_routes_and_shutdown_are_unchanged():
    with TestClient(main.app) as c:
        assert deps._store is not None
        assert c.get("/health").status_code == 200
        assert len(c.get("/parties").json()) == 9
        assert c.get("/capabilities").status_code == 200  # local-only routes still answer
    assert deps._store is None  # closed at shutdown, as before


def test_c1_hosted_health_reflects_runtime_and_engine_availability(hosted):
    """5.10 readiness: an open in-memory runtime (no engine owner) is ready; one whose owner's engines answer is
    ready; an owner whose engine fails, one missing an engine, and a closed runtime are all 503 (fail closed)."""
    assert hosted.client.get("/health").status_code == 200

    class Conn:
        def __init__(self, ok): self.ok = ok
        def __enter__(self): return self
        def __exit__(self, *exc): return False
        def execute(self, _sql):
            if not self.ok:
                raise RuntimeError("database down")

    class Engine:
        def __init__(self, ok): self.ok = ok
        def connect(self): return Conn(self.ok)

    rt = hosted.runtime
    rt._owner = SimpleNamespace(control=Engine(True), runtime=Engine(True))
    try:
        assert hosted.client.get("/health").status_code == 200
        rt._owner = SimpleNamespace(control=Engine(True), runtime=Engine(False))
        r = hosted.client.get("/health")
        assert r.status_code == 503 and r.json() == {"detail": "hosted runtime unavailable"}
        rt._owner = SimpleNamespace(runtime=Engine(True))  # no control engine
        assert hosted.client.get("/health").status_code == 503
    finally:
        rt._owner = None
    rt._closed = True
    try:
        assert hosted.client.get("/health").status_code == 503
    finally:
        rt._closed = False


def test_c1_invalid_mode_refuses_startup_requests_and_store_access(monkeypatch):
    monkeypatch.setenv(wc.MODE_ENV, "Hosted")
    with pytest.raises(wc.InvalidExecutionMode):
        with TestClient(main.app):
            pass
    r = TestClient(main.app, raise_server_exceptions=False).get("/health")
    assert r.status_code == 500 and r.json() == {"detail": wc.MISCONFIGURED}
    with pytest.raises(wc.InvalidExecutionMode):
        deps.get_store()
    assert deps._store is None


# ================================================================ C2: hosted activation gate
@pytest.mark.parametrize("gate", [False, True])
def test_c2_normal_startup_refuses_hosted_even_with_the_test_gate_open(monkeypatch, gate):
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", gate)
    with pytest.raises(wc.HostedModeUnavailable):
        with TestClient(main.app):
            pass
    assert deps._store is None and wc.active_runtime(main.app) is None


def test_c2_activation_needs_the_code_gate_not_configuration_or_a_resolver(monkeypatch):
    rt = make_runtime().runtime
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setenv("HOSTED_ACTIVATION_ENABLED", "1")  # configuration cannot open it
    with pytest.raises(wc.HostedModeUnavailable):
        wc.activate_hosted(main.app, rt)
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    monkeypatch.setenv(wc.MODE_ENV, "local")
    with pytest.raises(wc.HostedModeUnavailable):  # the gate alone is not enough either: the mode must be hosted
        wc.activate_hosted(main.app, rt)
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    with pytest.raises(wc.HostedModeUnavailable):  # nor a closed runtime
        rt.close()
        wc.activate_hosted(main.app, rt)
    assert wc.active_runtime(main.app) is None


def test_c2_hosted_without_an_active_runtime_fails_closed_and_never_falls_back(monkeypatch):
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    c = TestClient(main.app, raise_server_exceptions=False)
    for path in ("/health", "/parties", "/rates", "/settings", "/owner/outbox", "/simulate/outbox"):
        r = c.get(path, headers=A)
        assert r.status_code == 503 and r.json() == {"detail": wc.UNAVAILABLE}, path
    assert c.post("/enquiries", json={}).status_code == 503
    with pytest.raises(wc.WorkspaceContextMissing):
        deps.get_store()
    assert deps._store is None  # the local singleton was never opened


def test_c2_client_supplied_workspace_identifiers_never_select_a_workspace(hosted):
    sneaky = {"X-Workspace-Id": "wsA", "X-Workspace": "wsA", "Cookie": "workspace=wsA; schema=ws_aaaaaaaaaaaaaaaa"}
    for path in ("/owner/outbox", "/owner/outbox?workspace=wsA&schema=ws_aaaaaaaaaaaaaaaa"):
        r = hosted.client.get(path, headers=sneaky)
        assert r.status_code == 403 and r.json() == {"detail": wc.ACCESS_REFUSED}
    r = hosted.client.get("/owner/outbox?workspace=wsA", headers={**sneaky, **B})  # authenticated as B
    assert r.status_code == 200 and r.json() == ["hello from B"]
    assert hosted.stores.calls == ["wsB"]


def test_c2_a_closed_runtime_fails_closed(hosted):
    assert hosted.client.get("/owner/outbox", headers=A).status_code == 200
    hosted.runtime.close()
    r = hosted.client.get("/owner/outbox", headers=A)
    assert r.status_code == 503 and r.json() == {"detail": wc.UNAVAILABLE}


def test_c2_the_hosted_lifespan_creates_nothing_while_the_gate_is_closed(monkeypatch):
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    built = []

    async def go():
        async with wc.hosted_lifespan(FastAPI(), lambda: built.append(1)):
            pass
    with pytest.raises(wc.HostedModeUnavailable):
        asyncio.run(go())
    assert built == []


def test_c2_the_gate_is_closed_in_the_source_and_its_requirements_are_recorded():
    import inspect
    assert "HOSTED_ACTIVATION_ENABLED = False" in inspect.getsource(wc)
    reqs = " ".join(wc.HOSTED_ACTIVATION_REQUIREMENTS)
    assert "TEMPORARY" in reqs and "authentication" in reqs and "pooler" in reqs


# ================================================================ C3: workspace resolution
def test_c3_a_trusted_reference_resolves_the_intended_store_only(hosted):
    assert hosted.client.get("/owner/outbox", headers=A).json() == ["hello from A"]
    assert [e["product"] for e in hosted.client.get("/enquiries", headers=A).json()] == ["bracket A"]
    assert [e["product"] for e in hosted.client.get("/enquiries", headers=B).json()] == ["bracket B"]
    assert hosted.directory.lookups == ["wsA", "wsA", "wsB"] and hosted.stores.calls == ["wsA", "wsA", "wsB"]


@pytest.mark.parametrize("case", ["no_token", "unknown_token", "unknown_workspace", "inactive", "mismatched_record",
                                  "membership_returns_a_string"])
def test_c3_unknown_inactive_or_mismatched_workspaces_fail_closed(monkeypatch, case):
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    records = {"wsA": record("wsA", SCHEMA_A, OWNER_A), "wsB": record("wsB", SCHEMA_B, OWNER_B)}
    tokens = {"token-a": "wsA", "token-b": "wsB", "token-x": "wsX"}
    headers = A
    if case == "no_token":
        headers = {}
    elif case == "unknown_token":
        headers = {"Authorization": "Bearer nope"}
    elif case == "unknown_workspace":
        headers = {"Authorization": "Bearer token-x"}
    elif case == "inactive":
        records["wsA"] = record("wsA", SCHEMA_A, OWNER_A, state="suspended")
    elif case == "mismatched_record":
        records["wsA"] = records["wsB"]  # a faulty directory answering with another workspace's record
    h = make_runtime(records=records, tokens=tokens)
    if case == "membership_returns_a_string":
        h.runtime._membership.resolve = lambda request: "wsA"
    wc.activate_hosted(main.app, h.runtime)
    try:
        r = TestClient(main.app, raise_server_exceptions=False).get("/owner/outbox", headers=headers)
    finally:
        wc.deactivate_hosted(main.app)
    assert r.status_code == 403 and r.json() == {"detail": wc.ACCESS_REFUSED}
    assert h.stores.calls == []  # no store was even resolved, let alone created


def test_c3_identities_are_validated_and_a_record_needs_a_trusted_schema_object():
    for bad in ("", "a/b", "x" * 65, None, 5, "ws A"):
        with pytest.raises(wc.WorkspaceAccessRefused):
            wc.WorkspaceRef(bad)
    with pytest.raises(TypeError):
        wc.WorkspaceRecord("wsA", "ws_aaaaaaaaaaaaaaaa")  # a string is not a WorkspaceSchema
    with pytest.raises(InvalidWorkspaceSchema):
        wc.WorkspaceRecord("wsA", WorkspaceSchema("public"))
    with pytest.raises(TypeError):
        wc.WorkspaceRecord("wsA", SCHEMA_A, config={"owner_phone": OWNER_A})


def _never_connect(engine):
    @event.listens_for(engine, "connect")
    def _fail(*_a):
        raise AssertionError("must not connect")
    return engine


@pytest.fixture
def placeholder_engines():
    import api.workspace_storage as wsg
    rt = _never_connect(wsg.make_runtime_engine(PG_PLACEHOLDER))
    ad = _never_connect(wsg.make_admin_engine(PG_PLACEHOLDER))
    yield rt, ad
    rt.dispose()
    ad.dispose()


def test_c3_the_production_store_resolver_returns_scoped_sql_stores_without_connecting(placeholder_engines):
    rt, _ad = placeholder_engines
    checked = []
    res = wc.SqlStoreResolver(rt, verify=lambda engine, ws: checked.append((engine, ws)))
    rec_a, rec_b = record("wsA", SCHEMA_A, OWNER_A), record("wsB", SCHEMA_B, OWNER_B)
    sa, sa2, sb = res.store_for(rec_a), res.store_for(rec_a), res.store_for(rec_b)
    assert type(sa) is SqlStore and sa.workspace == SCHEMA_A and sb.workspace == SCHEMA_B
    assert sa is not sa2 and sa.engine is rt and sa._owns_engine is False  # a new borrowing store per request
    assert (sa._owner_phone, sb._owner_phone) == (OWNER_A, OWNER_B)  # from the record, never OWNER_PHONE
    assert checked == [(rt, SCHEMA_A), (rt, SCHEMA_B)]  # each schema checked once, on the runtime engine
    assert rt.pool.checkedout() == 0


def test_c3_an_incompatible_schema_is_refused_and_never_repaired(placeholder_engines):
    rt, _ad = placeholder_engines

    def mismatch(engine, ws):
        raise SchemaMismatchError(f"workspace schema {ws.name} does not match")
    res = wc.SqlStoreResolver(rt, verify=mismatch)
    with pytest.raises(wc.WorkspaceUnavailable) as e:
        res.store_for(record("wsA", SCHEMA_A, OWNER_A))
    assert SCHEMA_A.name not in str(e.value)


def test_c3_the_store_resolver_refuses_the_admin_engine(placeholder_engines):
    from api.store_sql import WrongEngineRole
    with pytest.raises(WrongEngineRole):
        wc.SqlStoreResolver(placeholder_engines[1])


def test_c3_resolver_failures_are_sanitized_and_map_to_safe_statuses(hosted):
    def explode(request):
        raise RuntimeError("password=hunter2 for user secret_user")
    hosted.runtime._membership.resolve = explode
    r = hosted.client.get("/owner/outbox", headers=A)
    assert r.status_code == 503 and r.json() == {"detail": wc.WORKSPACE_UNAVAILABLE}
    assert "hunter2" not in r.text and "secret_user" not in r.text


# ================================================================ C4: context isolation
def _scope(wid, schema, store="store", owner=""):
    return wc.WorkspaceScope(wid, schema, store, wc.WorkspaceConfig(owner_phone=owner))


def test_c4_nested_scopes_restore_their_previous_context():
    a, a2, b = _scope("wsA", SCHEMA_A), _scope("wsA", SCHEMA_A), _scope("wsB", SCHEMA_B)
    with wc.workspace_scope(a):
        with wc.workspace_scope(a2):
            assert wc.current_scope() is a2
        assert wc.current_scope() is a
        with pytest.raises(wc.WorkspaceContextConflict):
            with wc.workspace_scope(b):
                pass
        assert wc.current_scope() is a
        with wc.workspace_scope(b, allow_switch=True):  # trusted internal switch
            assert wc.current_scope() is b
        assert wc.current_scope() is a
        with pytest.raises(RuntimeError):
            with wc.workspace_scope(a2):
                raise RuntimeError("inside")
        assert wc.current_scope() is a
    assert wc.current_scope() is None


def test_c4_missing_or_closed_hosted_context_raises_and_never_falls_back(monkeypatch):
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    with pytest.raises(wc.WorkspaceContextMissing):
        deps.get_store()
    s = _scope("wsA", SCHEMA_A)
    with wc.workspace_scope(s):
        assert deps.get_store() == "store"
        s.close()
        with pytest.raises(wc.WorkspaceContextClosed):
            deps.get_store()
    assert deps._store is None


def test_c4_a_workspace_context_in_local_mode_is_refused():
    with wc.workspace_scope(_scope("wsA", SCHEMA_A)):
        with pytest.raises(wc.WorkspaceContextConflict):
            deps.get_store()
    assert deps._store is None


def test_c4_sequential_requests_never_inherit_the_previous_workspace(hosted):
    seq = [(A, ["hello from A"]), (B, ["hello from B"]), (A, ["hello from A"])]
    for headers, expected in seq:
        assert hosted.client.get("/owner/outbox", headers=headers).json() == expected
    r = hosted.client.get("/owner/outbox")  # right after A: no token, no workspace
    assert r.status_code == 403
    assert wc.current_scope() is None


# ================================================================ C5 / C6: isolated app, production middleware
PROBE_ROUTES = wc.compile_routes([("GET", r"/probe/.*", True), ("GET", r"/public", False)])


def probe_app(record_into: list, after: list):
    app = FastAPI()
    app.add_middleware(wc.WorkspaceContextMiddleware, routes=PROBE_ROUTES)
    wc.register_error_handlers(app)

    def tag():
        s = deps.get_store()
        return s.tag

    @app.get("/probe/sync")
    def sync_route():
        record_into.append(wc.current_scope())
        return {"tag": tag()}

    @app.get("/probe/async")
    async def async_route():
        record_into.append(wc.current_scope())
        return {"tag": tag()}

    @app.get("/probe/threadpool")
    async def threadpool_route():
        return {"tag": await run_in_threadpool(tag)}

    @app.get("/probe/background")
    def background_route(background: BackgroundTasks):
        def task():
            after.append(("background", tag(), wc.current_scope().active))
        background.add_task(task)
        return {"tag": tag()}

    @app.get("/probe/bound-thread")
    def bound_thread():
        out = []
        t = threading.Thread(target=wc.bind_to_current_context(lambda: out.append(tag())))
        t.start()
        t.join(5)
        later = wc.bind_to_current_context(tag)
        after.append(("later", later))
        return {"tag": out[0]}

    @app.get("/probe/plain-thread")
    def plain_thread():
        out = []

        def run():
            try:
                out.append(tag())
            except Exception as e:  # noqa: BLE001
                out.append(type(e).__name__)
        t = threading.Thread(target=run)
        t.start()
        t.join(5)
        with ThreadPoolExecutor(1) as ex:
            out.append(ex.submit(lambda: (lambda: type(wc.current_scope()).__name__)()).result())
        return {"thread": out[0], "executor": out[1]}

    @app.get("/probe/twice")
    def twice():
        first = deps.get_store()
        time.sleep(0.02)
        second = deps.get_store()
        return {"same": first is second, "tag": first.tag, "owner": wc.current_config().owner_phone}

    @app.get("/probe/boom")
    def boom():
        record_into.append(wc.current_scope())
        raise RuntimeError("route failure")

    @app.get("/public")
    def public():
        return {"scope": wc.current_scope() is None}

    return app


class Tagged:
    def __init__(self, tag):
        self.tag = tag


@pytest.fixture
def probe(monkeypatch):
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    seen, after = [], []
    app = probe_app(seen, after)
    h = make_runtime(stores={"wsA": Tagged("A"), "wsB": Tagged("B")})
    wc.activate_hosted(app, h.runtime)
    yield SimpleNamespace(app=app, client=TestClient(app, raise_server_exceptions=False), seen=seen, after=after,
                          h=h)
    wc.deactivate_hosted(app)
    h.runtime.close()


def test_c5_success_closes_the_scope_and_resets_the_context(probe):
    assert probe.client.get("/probe/sync", headers=A).json() == {"tag": "A"}
    assert probe.seen[0].workspace_id == "wsA" and probe.seen[0].active is False
    assert wc.current_scope() is None


def test_c5_a_route_exception_still_closes_and_resets(probe):
    r = probe.client.get("/probe/boom", headers=A)
    assert r.status_code == 500 and "route failure" not in r.text
    assert probe.seen[0].active is False
    assert probe.client.get("/probe/sync").status_code == 403  # nothing carried over
    assert probe.client.get("/probe/sync", headers=B).json() == {"tag": "B"}


def test_c5_a_resolver_exception_never_sets_a_context(probe):
    probe.h.runtime._directory.lookup = lambda wid: (_ for _ in ()).throw(OSError("db down"))
    r = probe.client.get("/probe/sync", headers=A)
    assert r.status_code == 503 and probe.seen == [] and wc.current_scope() is None


def test_c5_cancellation_resets_the_context_and_closes_the_scope(monkeypatch):
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    h = make_runtime(stores={"wsA": Tagged("A"), "wsB": Tagged("B")})
    inner_seen, outcome = [], {}

    async def inner(scope, receive, send):
        inner_seen.append(wc.current_scope())
        await asyncio.sleep(3600)

    app_holder = SimpleNamespace(state=SimpleNamespace())
    mw = wc.WorkspaceContextMiddleware(inner, routes=PROBE_ROUTES)

    async def run():
        wc.activate_hosted(app_holder, h.runtime)
        scope = {"type": "http", "method": "GET", "path": "/probe/sync", "headers": [(b"authorization",
                                                                                     b"Bearer token-a")],
                 "app": app_holder}

        async def request():
            try:
                await mw(scope, None, None)
            except asyncio.CancelledError:
                outcome["after_cancel"] = wc.current_scope()
                raise
        task = asyncio.create_task(request())
        for _ in range(200):
            if inner_seen:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        outcome["outer"] = wc.current_scope()
    asyncio.run(run())
    assert inner_seen and inner_seen[0].workspace_id == "wsA"
    assert outcome == {"after_cancel": None, "outer": None} and inner_seen[0].active is False


# ================================================================ C12: cancellation and shutdown (Batch 5.3c.4)
# The installed AnyIO 4 / Starlette run_in_threadpool are exercised for real; nothing here models their behaviour.
# Every gate and handshake is bounded by GATE_S and released in a finally (fixture teardown included).
GATE_S = 30.0


def _until(pred, timeout: float = GATE_S) -> bool:
    """Bounded wait for a condition another thread makes true (short Event waits between checks, never a fixed
    sleep standing in for synchronisation)."""
    deadline, tick = time.monotonic() + timeout, threading.Event()
    while not pred():
        if time.monotonic() >= deadline:
            return False
        tick.wait(0.002)
    return True


class GatedMembership(TokenMembership):
    """While `blocking`, resolve() signals `entered` and waits (bounded) for `release`; then raises `fail` if given,
    else resolves like TokenMembership. `entries` counts every call that reached the resolver."""

    def __init__(self, *, fail=None):
        super().__init__({"token-a": "wsA", "token-b": "wsB"})
        self.entered, self.release, self.fail, self.blocking, self.entries = (threading.Event(), threading.Event(),
                                                                              fail, True, 0)

    def resolve(self, request):
        self.entries += 1
        if self.blocking:
            self.entered.set()
            if not self.release.wait(GATE_S):
                raise TimeoutError("the test gate was never released")
        if self.fail is not None:
            raise self.fail
        return super().resolve(request)


class RecordingOwner:
    """A SharedEngines stand-in: counts close() calls, records how many resolutions were in flight then, and can
    block (bounded) or fail."""

    def __init__(self, *, block=False, fail=None):
        self.calls, self.in_flight_seen, self.block, self.fail, self.runtime = 0, [], block, fail, None
        self.entered, self.release = threading.Event(), threading.Event()

    def close(self):
        self.calls += 1
        if self.runtime is not None:
            self.in_flight_seen.append(self.runtime.in_flight())  # the runtime lock is NOT held here
        if self.block:
            self.entered.set()
            if not self.release.wait(GATE_S):
                raise TimeoutError("the test gate was never released")
        if self.fail is not None:
            raise self.fail


@pytest.fixture
def gated(monkeypatch):
    """make(**kw) -> a HostedRuntime on in-memory stores with a GatedMembership, an optional RecordingOwner and a spy
    on the PRODUCTION open_scope (produced scopes, `done` once it returned or raised). Teardown releases every gate and
    requires every resolution to have ended."""
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    made = []

    def make(owner=None, **kw):
        h = make_runtime()
        m = GatedMembership(**kw)
        rt = wc.HostedRuntime(membership=m, directory=h.directory, stores=h.stores, owner=owner)
        if owner is not None:
            owner.runtime = rt
        produced, done = [], threading.Event()
        real = rt.open_scope

        def spy(request):
            try:
                s = real(request)
                produced.append(s)
                return s
            finally:
                done.set()
        rt.open_scope = spy  # the production middleware and handoff call runtime.open_scope: they reach the spy
        g = SimpleNamespace(rt=rt, m=m, h=h, owner=owner, produced=produced, done=done)
        made.append(g)
        return g
    try:
        yield make
    finally:
        for g in made:
            g.m.release.set()
            if g.owner is not None:
                g.owner.release.set()
        for g in made:
            assert g.rt.drain(GATE_S) == 0, "a resolution was still running at teardown"


def _mw(g, inner):
    holder = SimpleNamespace(state=SimpleNamespace())
    wc.activate_hosted(holder, g.rt)
    return holder, wc.WorkspaceContextMiddleware(inner, routes=PROBE_ROUTES)


def _http(holder, token: bytes = b"token-a") -> dict:
    return {"type": "http", "method": "GET", "path": "/probe/sync", "app": holder,
            "headers": [(b"authorization", b"Bearer " + token)]}


class Sent:
    def __init__(self):
        self.messages = []

    async def __call__(self, message):
        self.messages.append(message)

    @property
    def status(self):
        return next((m["status"] for m in self.messages if m["type"] == "http.response.start"), None)


async def _signalled(ev: threading.Event, timeout: float = GATE_S) -> None:
    assert await asyncio.to_thread(ev.wait, timeout), "handshake timed out"


def _in_thread(fn) -> tuple:
    """Run fn in a daemon thread; returns (thread, outcome dict: "result" or "error")."""
    out: dict = {}

    def run():
        try:
            out["result"] = fn()
        except BaseException as e:  # noqa: BLE001 - recorded for the assertion
            out["error"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, out


REQ = wc.HostedRequest("GET", "/probe/sync", ((b"authorization", b"Bearer token-a"),))


def test_c12_native_cancellation_during_resolution_closes_the_produced_scope_and_is_drained(gated):
    """R1. A NATIVE task.cancel() while the worker is inside the membership resolver: the request unwinds at once
    (CancelledError propagates, no context, the app never runs) but the worker is NOT stopped: the resolution stays
    counted in flight. When it finishes, the worker owns the scope it produced and closes it; it was never installed."""
    g = gated()
    ran, out = [], {}

    async def inner(scope, receive, send):
        ran.append(wc.current_scope())
    holder, mw = _mw(g, inner)

    async def go():
        task = asyncio.create_task(mw(_http(holder), None, None))
        await _signalled(g.m.entered)
        out["in_flight_blocked"] = g.rt.in_flight()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        out["after"] = wc.current_scope()
        out["in_flight_after_cancel"] = g.rt.in_flight()
    try:
        asyncio.run(go())
        assert out == {"in_flight_blocked": 1, "after": None, "in_flight_after_cancel": 1}
        assert not g.done.is_set() and g.produced == []  # the cancelled await did not end the worker's resolution
    finally:
        g.m.release.set()
    assert g.done.wait(GATE_S) and g.rt.drain(GATE_S) == 0
    (s,) = g.produced
    assert _until(lambda: not s.active)  # closed by its one owner: the worker (the request had gone)
    assert s.workspace_id == "wsA" and ran == [] and wc.current_scope() is None


def test_c12_anyio_cancellation_waits_for_the_worker_then_installs_closes_and_resets(gated):
    """R2. Cancellation delivered through an AnyIO cancel scope is shielded by run_in_threadpool: the request does not
    finish while the worker is blocked; once it returns, the scope is installed, the cancellation lands at the app's
    first checkpoint, and the middleware's finally resets the context and closes the scope."""
    g = gated()
    ran, out = [], {}

    async def inner(scope, receive, send):
        ran.append(wc.current_scope())
        await asyncio.sleep(GATE_S)  # the app's first checkpoint: where the pending cancellation lands
    holder, mw = _mw(g, inner)

    async def go():
        box = {}

        async def request():
            with anyio.CancelScope() as cs:
                box["cs"] = cs
                await mw(_http(holder), None, None)
            out["cancelled_caught"] = cs.cancelled_caught
        task = asyncio.create_task(request())
        try:
            await _signalled(g.m.entered)
            box["cs"].cancel()
            for _ in range(100):  # 100 loop iterations: every chance AnyIO has to deliver the cancellation
                await asyncio.sleep(0)
            out["done_while_blocked"] = task.done()
            out["in_flight_while_blocked"] = g.rt.in_flight()
        finally:
            g.m.release.set()
        await asyncio.wait_for(task, GATE_S)
        out["after"] = wc.current_scope()
    asyncio.run(go())
    assert out == {"done_while_blocked": False, "in_flight_while_blocked": 1, "cancelled_caught": True,
                   "after": None}
    (s,) = g.produced
    assert ran == [s] and s.active is False and g.rt.in_flight() == 0


def test_c12_a_scope_published_but_not_yet_taken_is_closed_by_the_cancelled_request(gated, monkeypatch):
    """The result-publication race: the worker has produced and published the scope, and the request is cancelled
    before it takes it. Seam: a wrapper around the PRODUCTION run_in_threadpool adds one checkpoint after the worker's
    result (where a native cancel can land). The request's abandon() closes the scope; the app never runs."""
    g = gated()
    g.m.blocking = False
    real = wc.run_in_threadpool

    async def inner(scope, receive, send):
        pytest.fail("the app must not run")
    holder, mw = _mw(g, inner)

    async def go():
        arrived, hold = asyncio.Event(), asyncio.Event()

        async def gated_run(fn, *args):
            result = await real(fn, *args)
            arrived.set()
            await hold.wait()
            return result
        monkeypatch.setattr(wc, "run_in_threadpool", gated_run)
        task = asyncio.create_task(mw(_http(holder), None, None))
        await asyncio.wait_for(arrived.wait(), GATE_S)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(go())
    (s,) = g.produced
    assert s.active is False and g.rt.in_flight() == 0 and wc.current_scope() is None


def test_c12_cancellation_before_the_worker_starts_resolves_nothing(gated):
    """Cancelled while queued for a worker (the AnyIO thread limiter is full): the resolution never starts, nothing
    is counted, no resolver is called, now or later."""
    g = gated()
    g.m.blocking = False

    async def inner(scope, receive, send):
        pytest.fail("the app must not run")
    holder, mw = _mw(g, inner)

    async def go():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 1  # this event loop only
        hold, inside = threading.Event(), threading.Event()
        blocker = asyncio.create_task(run_in_threadpool(lambda: (inside.set(), hold.wait(GATE_S))))
        try:
            await _signalled(inside)
            task = asyncio.create_task(mw(_http(holder), None, None))
            for _ in range(20):  # let it reach the limiter
                await asyncio.sleep(0)
            assert not task.done() and g.rt.in_flight() == 0
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            hold.set()
        await asyncio.wait_for(blocker, GATE_S)
        await run_in_threadpool(lambda: None)  # the freed worker has run whatever was queued
    asyncio.run(go())
    assert g.m.entries == 0 and g.produced == [] and g.rt.in_flight() == 0


class _CountingScope(wc.WorkspaceScope):
    __slots__ = ("closes",)

    def __init__(self):
        super().__init__("wsA", SCHEMA_A, object(), wc.WorkspaceConfig())
        self.closes = 0

    def close(self):
        self.closes += 1
        super().close()


def test_c12_the_scope_handoff_has_exactly_one_owner_in_every_order():
    calls = []
    fake = SimpleNamespace(open_scope=lambda request: calls.append(1) or _CountingScope())
    h = wc._ScopeHandoff()
    h.abandon()
    assert h.resolve(fake, REQ) is None and calls == []  # abandoned before it started: nothing is touched
    h = wc._ScopeHandoff()
    s = h.resolve(fake, REQ)
    assert h.take() is s and h.take() is None and s.closes == 0  # taken: the request owns it (its finally closes it)
    h = wc._ScopeHandoff()
    s = h.resolve(fake, REQ)
    h.abandon()
    h.abandon()
    assert s.closes == 1 and h.take() is None  # published then abandoned: closed once, never handed out
    for _ in range(300):  # the worker publishing races the request giving up: exactly one close, never a hand-out
        h, made, barrier = wc._ScopeHandoff(), [], threading.Barrier(2)
        src = SimpleNamespace(open_scope=lambda request: made.append(_CountingScope()) or made[-1])
        t, out = _in_thread(lambda: (barrier.wait(GATE_S), h.resolve(src, REQ))[1])
        barrier.wait(GATE_S)
        h.abandon()
        t.join(GATE_S)
        assert not t.is_alive() and "error" not in out
        assert h.take() is None
        assert all(s.closes == 1 for s in made) and len(made) <= 1


def test_c12_close_waits_for_an_in_flight_resolution_and_hands_out_no_scope_after_closing_began(gated):
    """R4. close() during a resolution: no new resolution starts, the owner is NOT closed while the resolution runs,
    the resolution hands out no scope (closing began), and the owner closes exactly once, after it ended, without the
    runtime lock held."""
    owner = RecordingOwner()
    g = gated(owner=owner)
    t, res = _in_thread(lambda: g.rt.open_scope(REQ))
    closer = None
    try:
        assert g.m.entered.wait(GATE_S)
        closer, closed = _in_thread(lambda: g.rt.close(GATE_S))
        assert _until(lambda: g.rt.closed)
        with pytest.raises(wc.HostedModeUnavailable):
            g.rt.open_scope(REQ)  # refused before any resolver is called
        assert owner.calls == 0 and g.rt.in_flight() == 1 and g.m.entries == 1
    finally:
        g.m.release.set()
    t.join(GATE_S)
    closer.join(GATE_S)
    assert isinstance(res.get("error"), wc.HostedModeUnavailable) and g.produced == []
    assert closed == {"result": True} and owner.calls == 1 and owner.in_flight_seen == [0] and g.rt.owner_closed


def test_c12_a_drain_timeout_keeps_the_owner_open_refuses_new_work_and_a_later_close_finishes(gated):
    """R5. A bounded drain that times out terminates nothing and reports nothing closed: the owner stays open, the
    runtime refuses new work (and is no longer active for requests); a later close() finishes the cleanup once."""
    owner = RecordingOwner()
    g = gated(owner=owner)
    holder = SimpleNamespace(state=SimpleNamespace())
    wc.activate_hosted(holder, g.rt)
    t, res = _in_thread(lambda: g.rt.open_scope(REQ))
    try:
        assert g.m.entered.wait(GATE_S)
        assert g.rt.close(0.05) is False
        assert owner.calls == 0 and g.rt.closed and not g.rt.owner_closed and g.rt.drain(0) == 1
        assert wc.active_runtime(holder) is None
        with pytest.raises(wc.HostedModeUnavailable):
            g.rt.open_scope(REQ)
        assert g.m.entries == 1
    finally:
        g.m.release.set()
    t.join(GATE_S)
    assert isinstance(res.get("error"), wc.HostedModeUnavailable)
    assert g.rt.close(GATE_S) is True and owner.calls == 1 and g.rt.owner_closed
    assert g.rt.close(0) is True and owner.calls == 1


def test_c12_a_resolver_error_after_cancellation_is_drained_and_later_requests_get_their_own_workspace(gated):
    """R3 + R6. The worker finishes AFTER its request was cancelled, by raising: nothing is produced, the count
    returns to zero; later requests for A then B on the same runtime see only their own scope, and no context
    survives on the event loop."""
    g = gated(fail=OSError("directory unreachable"))
    seen = []

    async def inner(scope, receive, send):
        s = wc.require_scope()
        seen.append((s.workspace_id, s.store, s.active))
    holder, mw = _mw(g, inner)

    async def go():
        task = asyncio.create_task(mw(_http(holder), None, None))
        try:
            await _signalled(g.m.entered)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            g.m.release.set()
        assert await asyncio.to_thread(g.rt.drain, GATE_S) == 0
        g.m.blocking, g.m.fail = False, None
        for token in (b"token-a", b"token-b", b"token-a"):
            sent = Sent()
            await mw(_http(holder, token), None, sent)
            assert wc.current_scope() is None
    asyncio.run(go())
    assert g.done.is_set() and len(g.produced) == 3 and all(not s.active for s in g.produced)
    assert seen == [("wsA", g.h.a, True), ("wsB", g.h.b, True), ("wsA", g.h.a, True)]


def test_c12_concurrent_close_calls_close_the_owner_once_and_never_report_it_closed_early(gated):
    owner = RecordingOwner(block=True)
    g = gated(owner=owner)
    first, out1 = _in_thread(lambda: g.rt.close(GATE_S))
    others = []
    try:
        assert owner.entered.wait(GATE_S)
        assert g.rt.close(0.05) is False and owner.calls == 1  # another close is disposing: not closed, not repeated
        assert g.rt.owner_state == "closing"
        probe, got = _in_thread(g.rt.in_flight)  # the runtime lock is free while the owner is being closed
        probe.join(GATE_S)
        assert got == {"result": 0}
        barrier = threading.Barrier(6)
        others = [_in_thread(lambda: (barrier.wait(GATE_S), g.rt.close(GATE_S))[1]) for _ in range(6)]
    finally:
        owner.release.set()
    first.join(GATE_S)
    for t, _o in others:
        t.join(GATE_S)
    assert out1 == {"result": True} and [o for _t, o in others] == [{"result": True}] * 6
    assert owner.calls == 1 and g.rt.owner_closed


def test_c12_an_owner_close_failure_is_never_reported_as_closed(gated):
    owner = RecordingOwner(fail=RuntimeError("dispose failed"))
    g = gated(owner=owner)
    with pytest.raises(RuntimeError, match="dispose failed"):
        g.rt.close(1)
    assert not g.rt.owner_closed and g.rt.close(1) is False and owner.calls == 1
    assert g.rt.owner_state == "failed"  # distinguishable from a deferred close (state "open" / "closing")


def test_c12_after_a_successful_close_a_queued_resolution_never_reaches_a_resolver(gated):
    """A request already admitted and queued for a worker when the runtime closes: when it finally starts it is
    refused before any resolver (403), and the closed owner is never touched again."""
    owner = RecordingOwner()
    g = gated(owner=owner)
    g.m.blocking = False

    async def inner(scope, receive, send):
        pytest.fail("the app must not run")
    holder, mw = _mw(g, inner)
    sent = Sent()

    async def go():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 1
        hold, inside = threading.Event(), threading.Event()
        blocker = asyncio.create_task(run_in_threadpool(lambda: (inside.set(), hold.wait(GATE_S))))
        try:
            await _signalled(inside)
            task = asyncio.create_task(mw(_http(holder), None, sent))
            for _ in range(20):
                await asyncio.sleep(0)
            assert not task.done()
            assert g.rt.close(0) is True and owner.calls == 1  # nothing in flight: closed at once
        finally:
            hold.set()
        await asyncio.wait_for(blocker, GATE_S)
        await asyncio.wait_for(task, GATE_S)
    asyncio.run(go())
    assert sent.status == 403 and g.m.entries == 0 and g.produced == [] and owner.calls == 1
    with pytest.raises(wc.HostedModeUnavailable):
        g.rt.open_scope(REQ)
    assert g.m.entries == 0


def test_c12_the_hosted_lifespan_leaves_the_engines_open_when_the_drain_times_out(gated, monkeypatch, caplog):
    monkeypatch.setattr(wc, "DRAIN_TIMEOUT_S", 0.05)
    owner = RecordingOwner()
    g = gated(owner=owner)
    app = FastAPI()

    async def go():
        async with wc.hosted_lifespan(app, lambda: g.rt):
            t, _res = _in_thread(lambda: g.rt.open_scope(REQ))
            await _signalled(g.m.entered)
        return t
    try:
        t = asyncio.run(go())
        assert owner.calls == 0 and wc.active_runtime(app) is None and "were not closed" in caplog.text
    finally:
        g.m.release.set()
    t.join(GATE_S)
    assert g.rt.close(GATE_S) is True and owner.calls == 1


def test_c12_a_normal_request_leaves_nothing_in_flight(hosted):
    assert hosted.client.get("/owner/outbox", headers=A).json() == ["hello from A"]
    assert hosted.runtime.in_flight() == 0 and wc.current_scope() is None


def test_c6_sync_async_and_threadpool_routes_see_the_request_workspace(probe):
    for path in ("/probe/sync", "/probe/async", "/probe/threadpool"):
        assert probe.client.get(path, headers=A).json() == {"tag": "A"}, path
        assert probe.client.get(path, headers=B).json() == {"tag": "B"}, path


def test_c6_background_tasks_run_inside_the_request_scope_and_not_after(probe):
    assert probe.client.get("/probe/background", headers=B).json() == {"tag": "B"}
    assert probe.after == [("background", "B", True)]


def test_c6_explicitly_bound_threads_work_and_lose_authority_when_the_request_ends(probe):
    assert probe.client.get("/probe/bound-thread", headers=A).json() == {"tag": "A"}
    (_, later), = probe.after
    with pytest.raises(wc.WorkspaceContextClosed):
        later()  # a detached continuation after the request: refused


def test_c6_plain_threads_and_executors_cannot_obtain_a_hosted_store(probe):
    assert probe.client.get("/probe/plain-thread", headers=A).json() == {"thread": "WorkspaceContextMissing",
                                                                        "executor": "NoneType"}


def test_c6_public_hosted_routes_run_without_a_workspace(probe):
    assert probe.client.get("/public").json() == {"scope": True}
    assert probe.h.membership.calls == 0


# ================================================================ C7: overlapping requests, identical ids
class SlowStore:
    """Delegates to a real InMemoryStore, sleeping inside each read so requests overlap in the threadpool."""

    def __init__(self, inner, tag):
        self._inner, self.tag = inner, tag

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def slow(*a, **kw):
            time.sleep(0.01)
            return attr(*a, **kw)
        return slow


def test_c7_overlapping_requests_with_identical_ids_stay_in_their_workspace(monkeypatch):
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setenv("OWNER_PHONE", GLOBAL_OWNER)
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    base = make_runtime()
    h = make_runtime(stores={"wsA": SlowStore(base.a, "A"), "wsB": SlowStore(base.b, "B")})
    wc.activate_hosted(main.app, h.runtime)

    async def go():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            reqs = []
            for i in range(24):
                hdr, tag = (A, "A") if i % 2 == 0 else (B, "B")
                path = ("/owner/outbox", "/runs", "/enquiries", "/settings")[i % 4]
                reqs.append((tag, path, c.get(path, headers=hdr)))
            return [(tag, path, await r) for tag, path, r in
                    [(t, p, asyncio.ensure_future(coro)) for t, p, coro in reqs]]
    try:
        results = asyncio.run(go())
    finally:
        wc.deactivate_hosted(main.app)
        h.runtime.close()
    owner = {"A": OWNER_A, "B": OWNER_B}
    for tag, path, r in results:
        assert r.status_code == 200, (tag, path)
        body = r.json()
        if path == "/owner/outbox":
            assert body == [f"hello from {tag}"]
        elif path == "/runs":
            assert [x["event_id"] for x in body] == [f"ev_{tag}"]
        elif path == "/enquiries":
            assert [x["product"] for x in body] == [f"bracket {tag}"]
        else:
            assert body["owner_phone"] == whatsapp.mask_phone(owner[tag])
            assert body["owner_phone"] != whatsapp.mask_phone(GLOBAL_OWNER)


def test_c7_one_request_uses_one_store_and_its_own_config_under_overlap(probe):
    out, lock = [], threading.Lock()

    def call(i):
        hdr, tag = (A, "A") if i % 2 == 0 else (B, "B")
        body = probe.client.get("/probe/twice", headers=hdr).json()
        with lock:
            out.append((tag, body))
    ts = [threading.Thread(target=call, args=(i,)) for i in range(16)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert len(out) == 16 and not any(t.is_alive() for t in ts)
    owner = {"A": OWNER_A, "B": OWNER_B}
    for tag, body in out:
        assert body == {"same": True, "tag": tag, "owner": owner[tag]}


# ================================================================ C8: lifecycle and ownership
class Owner:
    def __init__(self, runtime=None):
        self.runtime, self.closed = runtime, 0

    def close(self):
        self.closed += 1


def test_c8_the_hosted_lifespan_activates_then_deactivates_and_closes_once(monkeypatch):
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    app, owner, h = FastAPI(), Owner(), make_runtime()
    rt = wc.HostedRuntime(membership=h.membership, directory=h.directory, stores=h.stores, owner=owner)

    async def go():
        async with wc.hosted_lifespan(app, lambda: rt) as got:
            assert got is rt and wc.active_runtime(app) is rt
    asyncio.run(go())
    assert wc.active_runtime(app) is None and owner.closed == 1
    rt.close()
    assert owner.closed == 1


def test_c8_partial_startup_failures_clean_up(monkeypatch):
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    h, owner = make_runtime(), Owner(runtime=object())

    def bad_resolver(runtime_engine):
        raise RuntimeError("cannot build store resolver")
    with pytest.raises(RuntimeError):
        wc.HostedRuntime.build(lambda: owner, membership=h.membership, directory=h.directory,
                               store_resolver=bad_resolver)
    assert owner.closed == 1
    app, owner2 = FastAPI(), Owner()
    first = wc.HostedRuntime(membership=h.membership, directory=h.directory, stores=h.stores)
    wc.activate_hosted(app, first)
    rt2 = wc.HostedRuntime(membership=h.membership, directory=h.directory, stores=h.stores, owner=owner2)

    async def go():
        async with wc.hosted_lifespan(app, lambda: rt2):
            pass
    with pytest.raises(wc.HostedModeUnavailable):  # already active: the second runtime is closed, not leaked
        asyncio.run(go())
    assert owner2.closed == 1 and wc.active_runtime(app) is first


def test_c8_shared_engines_are_owned_centrally_and_a_store_close_never_disposes_them(monkeypatch,
                                                                                  placeholder_engines):
    import api.workspace_storage as wsg
    rt, ad = placeholder_engines
    disposed = []
    monkeypatch.setattr(rt, "dispose", lambda: disposed.append("runtime"))
    monkeypatch.setattr(ad, "dispose", lambda: disposed.append("admin"))
    h = make_runtime()
    runtime = wc.HostedRuntime.build(lambda: wsg.SharedEngines(rt, ad), membership=h.membership,
                                     directory=h.directory, store_resolver=lambda e: wc.SqlStoreResolver(
                                         e, verify=lambda engine, ws: None))
    store = runtime._stores.store_for(record("wsA", SCHEMA_A, OWNER_A))
    store.close()
    assert disposed == []
    assert runtime._stores._engine is rt and ad not in vars(runtime._stores).values()  # admin never reachable
    assert all(v is not ad for v in vars(runtime).values())
    runtime.close()
    runtime.close()
    assert disposed == ["runtime", "admin"]


def test_c8_a_request_scope_holds_no_connection_or_engine_reference_of_its_own(probe):
    probe.client.get("/probe/sync", headers=A)
    s = probe.seen[0]
    assert set(wc.WorkspaceScope.__slots__) == {"workspace_id", "schema", "store", "config", "principal", "kind", "_open"}
    assert "ws_" not in repr(s) and OWNER_A not in repr(s)
    # 5.4: the principal is plain request-scoped data (strings), never an engine, connection or store
    from dataclasses import fields
    assert isinstance(s.principal, wc.Principal) and s.principal.workspace_id == "wsA"
    assert all(v is None or isinstance(v, str) for v in (getattr(s.principal, f.name) for f in fields(s.principal)))


# ================================================================ C9: unsafe hosted operations
def _route_samples():
    """Every HTTP route the real app serves: its own routes, the docs routes, and the four included routers (FastAPI
    0.165 keeps included routers as _IncludedRouter entries, so they are walked explicitly)."""
    from api import approvals, auth_routes, contact_routes, hosted_agent_routes, hosted_approval_routes, hosted_provider_routes, hosted_rate_routes
    from starlette.routing import Route
    routes = list(main.app.routes)
    for router in (whatsapp.router, approvals.router, assisted.router, manual.router, auth_routes.router,
                   contact_routes.router, hosted_approval_routes.router, hosted_agent_routes.router,
                   hosted_provider_routes.router, hosted_rate_routes.router):
        routes += list(router.routes)
    for r in routes:
        if not isinstance(r, Route):
            continue
        path = r.path_format.replace("{", "").replace("}", "")
        for m in sorted(r.methods or ()):
            if m != "HEAD":
                yield m, path, r.path


def test_c9_every_real_route_not_on_the_allowlist_is_refused_before_it_runs(hosted, monkeypatch):
    def tripwire(*a, **kw):
        raise AssertionError("side effect reached")
    monkeypatch.setattr(deps, "run_agent", tripwire)
    monkeypatch.setattr(httpx.Client, "send", tripwire)
    log_before, seen_before = whatsapp.transport_log(), dict(whatsapp._seen_ids)
    bindings_before = dict(manual._bindings)
    imports_before = {k: dict(t.entries) for k, t in (("i", assisted._imports), ("o", assisted._instructions),
                                                      ("a", assisted._audio))}
    refused = allowed = 0
    samples = list(_route_samples())
    templates = {t for _m, _s, t in samples}
    assert {"/webhook/whatsapp", "/approvals/{approval_id}/decide", "/approvals/{approval_id}/whatsapp-link",
            "/assisted/import", "/owner/instruction", "/market", "/docs", "/auth/login", "/auth/session"} <= templates
    for method, sample, template in samples:
        r = hosted.client.request(method, sample, headers=A, json={})
        if wc.hosted_route(method, sample) is None:
            assert r.status_code == 403 and r.json() == {"detail": wc.NOT_IN_HOSTED}, (method, template)
            refused += 1
        elif template.startswith("/auth/"):
            # 5.4: this 5.3 runtime has no authenticator: login is unavailable (503), the authenticated routes
            # refuse (401). A bearer token stand-in never authenticates them.
            # 5.5: the onboarding routes answer 503 too (no authenticator) and never reach provisioning.
            assert r.status_code == (503 if template in ("/auth/login", "/auth/registration", "/auth/register")
                                     else 401), (method, template)
            allowed += 1
        else:
            assert r.status_code != 403 or r.json() != {"detail": wc.NOT_IN_HOSTED}, (method, template)
            allowed += 1
    assert allowed == len(wc.ROUTE_POLICY) == len(wc.HOSTED_ROUTES) + len(wc.AUTH_ROUTES) + len(wc.ONBOARDING_ROUTES)
    assert refused == len(samples) - allowed and refused >= 20
    # /health and the four /auth routes resolve no workspace store
    assert set(hosted.stores.calls) <= {"wsA"} and len(hosted.stores.calls) == len(wc.HOSTED_ROUTES) - 1
    assert whatsapp.transport_log() == log_before and dict(whatsapp._seen_ids) == seen_before
    assert dict(manual._bindings) == bindings_before
    assert {k: dict(t.entries) for k, t in (("i", assisted._imports), ("o", assisted._instructions),
                                            ("a", assisted._audio))} == imports_before
    for name, store in (("A", hosted.a), ("B", hosted.b)):  # nothing written to either workspace
        assert store.owner_messages() == [f"hello from {name}"] and len(store.list_enquiries()) == 1


def test_c9_websockets_and_unknown_paths_are_refused_in_hosted_mode(hosted):
    assert hosted.client.get("/not-a-route", headers=A).status_code == 403
    assert hosted.client.options("/parties", headers={**A, "Origin": "http://x"}).status_code in (200, 403)
    assert hosted.client.get("/parties/", headers=A).status_code == 403  # exact paths only


GUARDED = [
    ("process_event", lambda: deps.process_event(AgentEvent(id="ev_x", kind=EventKind.owner_message, text="hi",
                                                            created_at=datetime(2026, 12, 1)))),
    ("require_agent", lambda: deps.require_agent()),
    ("get_llm", lambda: deps.get_llm()),
    ("handle_inbound", lambda: whatsapp.handle_inbound("910000003333", "hello", None, "text")),
    ("handle_button", lambda: whatsapp.handle_button(OWNER_A, "approve:appr_1")),
    ("decide_rate", lambda: whatsapp.decide_rate("rate_1", True)),
    ("_send", lambda: whatsapp._send("910000003333", "text", "hello")),
    ("send_text", lambda: whatsapp.send_text("910000003333", "hello")),
    ("deliver_run_notifications", lambda: whatsapp.deliver_run_notifications(None, ["x"], [], [])),
    ("download_media", lambda: whatsapp.download_media("abc123")),
    ("contact_for", lambda: manual.contact_for(None, "s_sharma")),
    ("bind", lambda: manual.bind("appr_1", "s_sharma", "910000003333")),
    ("click_to_chat_url", lambda: manual.click_to_chat_url("910000003333", "hello")),
    ("_require_manual", lambda: manual._require_manual()),
    ("_require_assisted", lambda: assisted._require_assisted()),
    ("_require_owner_instructions", lambda: assisted._require_owner_instructions()),
    ("_require_audio_import", lambda: assisted._require_audio_import()),
]


@pytest.mark.parametrize("name,call", GUARDED, ids=[g[0] for g in GUARDED])
def test_c9_side_effecting_entry_points_refuse_in_hosted_mode_even_off_the_http_path(monkeypatch, name, call):
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setattr(deps, "run_agent", lambda *a, **kw: pytest.fail("agent ran"))
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **kw: pytest.fail("provider called"))
    log_before, bindings_before = whatsapp.transport_log(), dict(manual._bindings)
    with wc.workspace_scope(_scope("wsA", SCHEMA_A, store=seeded(OWNER_A), owner=OWNER_A)):
        with pytest.raises(wc.HostedOperationRefused):
            call()
    assert whatsapp.transport_log() == log_before and dict(manual._bindings) == bindings_before
    assert deps._store is None


def test_c9_the_webhook_refuses_before_reading_the_body_or_scheduling_work(monkeypatch):
    from starlette.requests import Request
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    reads = []

    async def receive():
        reads.append(1)
        return {"type": "http.request", "body": b"{}", "more_body": False}
    req = Request({"type": "http", "method": "POST", "path": "/webhook/whatsapp", "headers": []}, receive)
    bg = BackgroundTasks()
    with pytest.raises(wc.HostedOperationRefused):
        asyncio.run(whatsapp.inbound(req, bg))
    assert reads == [] and bg.tasks == []


def test_c9_hosted_refusals_are_sanitized_through_the_error_handler(probe):
    @probe.app.get("/probe/refused")
    def refused():
        deps.require_agent()
    r = probe.client.get("/probe/refused", headers=A)
    assert r.status_code == 403 and r.json() == {"detail": wc.NOT_IN_HOSTED}


# ================================================================ C10: configuration isolation
def test_c10_each_workspace_sees_its_own_owner_identity_never_the_global_one(hosted):
    a = hosted.client.get("/settings", headers=A).json()["owner_phone"]
    b = hosted.client.get("/settings", headers=B).json()["owner_phone"]
    assert (a, b) == (whatsapp.mask_phone(OWNER_A), whatsapp.mask_phone(OWNER_B))
    assert whatsapp.mask_phone(GLOBAL_OWNER) not in (a, b)


def test_c10_workspace_config_is_immutable_and_per_scope():
    cfg = wc.WorkspaceConfig(owner_phone=OWNER_A, unit_name="Alpha Fab")
    with pytest.raises(Exception):
        cfg.owner_phone = OWNER_B
    with wc.workspace_scope(wc.WorkspaceScope("wsA", SCHEMA_A, "s", cfg)):
        assert wc.current_config() is cfg
    with pytest.raises(wc.WorkspaceContextMissing):
        wc.current_config()


def test_c10_local_business_configuration_is_unchanged(monkeypatch):
    monkeypatch.setenv("OWNER_PHONE", GLOBAL_OWNER)
    deps.close_store()
    with TestClient(main.app) as c:
        assert c.get("/settings").json()["owner_phone"] == whatsapp.mask_phone(GLOBAL_OWNER)


# ================================================================ C9 (review 1): GET routes audited, not assumed
# Independent expectations: written out by hand from reading every route's source and its store calls, NOT derived
# from wc.HOSTED_ROUTES. A route added to HOSTED_ROUTES without being audited here fails test_c9_allowlist_is_exactly.
AUDITED_READ_ONLY = {  # (method, template): what it reads; no settlement, recovery, initialisation or global state
    ("GET", "/health"),                          # no store
    ("GET", "/rates"),                           # rates_for, get_party; engine.landed (pure)
    ("GET", "/parties"),                         # list_parties
    ("GET", "/enquiries"),                       # list_enquiries
    ("GET", "/enquiries/{enquiry_id}/result"),   # get_enquiry, get_result
    ("GET", "/freight-rates"),                   # freight_rates, get_party; engine.freight.all_in_trip (pure)
    ("GET", "/enquiries/{enquiry_id}/costing-diagnosis"),  # dry cost on a prospective view; saves nothing
    ("GET", "/runs"),                            # list_runs (no settle-on-read in api/main.py)
    ("GET", "/runs/{run_id}/steps"),             # steps_for
    ("GET", "/alerts"),                          # materials, settings, price_history, rates_for, freight_rates,
                                                 # get_party; engine.cost.price_moves (pure)
}
MUST_BE_REFUSED = {  # settlement, recovery, delivery, agent, provider or process-global paths
    ("POST", "/approvals/{approval_id}/decide"),          # approvals.decide -> record_delivery -> settle_run
    ("POST", "/approvals/{approval_id}/whatsapp-link"),   # manual -> record_delivery(refused) -> _settle_quietly
    ("POST", "/approvals/{approval_id}/manual-sent"),     # manual -> record_delivery -> _settle_quietly
    ("POST", "/rates/{rate_id}/confirm"), ("POST", "/rates/{rate_id}/reject"),  # decide_rate -> agent event
    ("GET", "/market"), ("GET", "/capabilities"),  # POST /enquiries and PUT /settings are admitted hosted (below)
    ("POST", "/simulate/message"), ("POST", "/simulate/button"), ("GET", "/simulate/outbox"),
    ("GET", "/webhook/whatsapp"), ("POST", "/webhook/whatsapp"),
}
STORE_WRITES = ("add_rate", "decide_rate", "save_settings", "save_settings_and_results", "add_enquiry", "save_result",
                "add_note", "save_run", "add_step", "add_approval", "decide_approval", "record_delivery",
                "outbox_owner", "new_id", "save_raw_input", "seed", "close")


class WriteTripwire:
    """A workspace store that serves reads and raises on ANY write method of the AgentStore protocol."""

    def __init__(self, inner):
        self._inner, self.reads, self.writes = inner, [], []

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if name in STORE_WRITES:
            def refuse(*a, **kw):
                self.writes.append(name)
                raise AssertionError(f"hosted GET wrote: {name}")
            return refuse
        if callable(attr):
            self.reads.append(name)
        return attr


def _settlement_states(s):
    """Data in which settle-on-read or delivery recovery COULD act: a run still waiting_approval although its only
    approvals are decided (one approved with no delivery record, one stuck in `sending`), plus an expired pending
    quote and a rejected rate request on another waiting run."""
    from shared.models import ApprovalRequest, DeliveryStatus, ApprovalStatus
    t = datetime(2026, 12, 1)
    s.save_run(AgentRun(id="run_wait", event_id="ev_w", status="waiting_approval", started_at=t,
                        final_text="Waiting for your approval of 2 messages."))
    s.save_run(AgentRun(id="run_wait2", event_id="ev_w2", status="waiting_approval", started_at=t))
    quote = dict(enquiry_id="enq_same", price_per_piece="120", valid_until="2026-12-02")
    for aid, run, action, args, to in (
            ("appr_1", "run_wait", "send_quote", quote, "b_auto"),
            ("appr_2", "run_wait", "request_rates", {"material": "MS angle", "qty_hint": None}, "s_sharma"),
            ("appr_3", "run_wait2", "send_quote", quote, "b_auto"),
            ("appr_4", "run_wait2", "request_rates", {"material": "MS angle", "qty_hint": None}, "s_gupta")):
        s.add_approval(ApprovalRequest(id=aid, run_id=run, action=action, args=args, preview_text="x",
                                       to_party_id=to, created_at=t))
    s.decide_approval("appr_1", ApprovalStatus.approved, "owner")   # approved, no delivery record: unsettled
    s.decide_approval("appr_2", ApprovalStatus.approved, "owner")
    assert s.record_delivery("appr_2", DeliveryStatus.sending)      # stuck send: a recovery candidate
    s.decide_approval("appr_4", ApprovalStatus.rejected, "owner")   # appr_3 stays pending and is already expired


def _snapshot(s):
    return ([r.model_dump() for r in s.list_runs()], [a.model_dump() for a in s.list_approvals()],
            s.owner_messages(), [e.model_dump() for e in s.list_enquiries()], s.settings().model_dump(),
            [r.model_dump() for r in s.rates_for("MS angle", True, True)], len(s.steps))


def _hosted_with(monkeypatch, store_a):
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setenv("OWNER_PHONE", GLOBAL_OWNER)
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    h = make_runtime()
    h.stores.stores["wsA"] = store_a
    wc.activate_hosted(main.app, h.runtime)
    return h


AUDITED_AUTH = {  # 5.4/5.5 authentication and onboarding
    ("POST", "/auth/login"): wc.PUBLIC,
    ("POST", "/auth/logout"): wc.AUTHENTICATED,
    ("GET", "/auth/session"): wc.AUTHENTICATED,
    ("POST", "/auth/workspace"): wc.AUTHENTICATED,
    ("GET", "/auth/registration"): wc.PUBLIC,  # 5.5 onboarding: creates only the registrant's OWN new workspace
    ("POST", "/auth/register"): wc.PUBLIC,
}

AUDITED_CONTACTS = {  # 5.6: owner CONFIGURE, no provider or send path
    ("GET", "/contacts"), ("GET", "/contacts/owner"), ("GET", "/contacts/{party_id}"),
    ("POST", "/contacts"), ("PATCH", "/contacts/owner"), ("PATCH", "/contacts/{party_id}"),
    ("PUT", "/contacts/{party_id}/permission"),  # 5.7: explicit owner-attested recipient permission
}
AUDITED_DECIDE = {  # 5.7: owner-only (DECIDE), every write fenced; never sends
    ("GET", "/enquiries/{enquiry_id}/price"), ("GET", "/owner/outbox"), ("GET", "/settings"),
    ("GET", "/approvals"), ("GET", "/quotes"),
    ("GET", "/hosted/approvals/{approval_id}/review"), ("GET", "/hosted/approvals/{approval_id}/audit"),
    ("POST", "/hosted/approvals/{approval_id}/decide"), ("POST", "/hosted/approvals/{approval_id}/whatsapp-link"),
    ("POST", "/hosted/approvals/{approval_id}/manual-sent"),
}
AUDITED_JOBS = {  # 5.8: durable agent jobs (OPERATE to submit or cancel; READ for the pure status read)
    ("POST", "/hosted/agent/jobs"): "operate", ("GET", "/hosted/agent/jobs/{job_id}"): "read",
    ("POST", "/hosted/agent/jobs/{job_id}/cancel"): "operate",
}
AUDITED_DECIDE.add(("POST", "/hosted/agent/import"))
AUDITED_DECIDE.add(("PUT", "/settings"))
AUDITED_DECIDE.add(("POST", "/hosted/enquiries"))
AUDITED_DECIDE.update({("GET", "/hosted/recipes"), ("POST", "/hosted/recipes")})
AUDITED_DECIDE.update({("POST", "/hosted/rates/{rate_id}/confirm"),
                       ("POST", "/hosted/rates/{rate_id}/reject"),
                       ("POST", "/hosted/rates/{rate_id}/gst-treatment"),  # guarded GST correction, fenced write
                       ("POST", "/enquiries/{enquiry_id}/recost")})  # in-place recost of one existing enquiry
AUDITED_PROVIDERS = {("GET", "/hosted/provider-capabilities"): "read",
                     ("POST", "/hosted/voice/transcribe"): "operate",
                     ("GET", "/hosted/market"): "read"}


def test_provider_capabilities_require_workspace_and_report_configured_features(hosted, monkeypatch):
    monkeypatch.setenv("USE_FAKE_LLM", "0")
    monkeypatch.setenv("GEMINI_API_KEY", "inert-test-key")
    monkeypatch.setenv("STT_PROVIDER", "groq")
    monkeypatch.setenv("STT_API_KEY", "inert-test-key")
    monkeypatch.setenv("COMMODITY_PRICE_API_KEY", "inert-test-key")
    assert hosted.client.get("/hosted/provider-capabilities").status_code == 403
    assert hosted.client.get("/hosted/provider-capabilities", headers=A).json() == {
        "real_agent": True, "voice_transcription": True, "market_benchmark": True}
    monkeypatch.setenv("USE_FAKE_LLM", "1")
    monkeypatch.setenv("STT_PROVIDER", "off")
    monkeypatch.delenv("COMMODITY_PRICE_API_KEY")
    assert hosted.client.get("/hosted/provider-capabilities", headers=B).json() == {
        "real_agent": False, "voice_transcription": False, "market_benchmark": False}


def test_hosted_voice_requires_workspace_and_returns_reviewable_transcript(hosted, monkeypatch):
    from agent import stt
    from api import hosted_provider_routes as providers
    monkeypatch.setenv("STT_PROVIDER", "groq")
    monkeypatch.setenv("STT_API_KEY", "inert-test-key")
    monkeypatch.setattr(providers, "_day", "")
    calls = []
    monkeypatch.setattr(stt, "transcribe_groq", lambda audio, filename: (calls.append((audio, filename)) or
                         {"transcript": "MS angle rate ninety", "language": "hi"}))
    headers = {**A, "content-type": "audio/ogg"}
    audio = b"OggS" + b"voice"
    assert hosted.client.post("/hosted/voice/transcribe", headers={"content-type": "audio/ogg"}, content=audio).status_code == 403
    assert hosted.client.post("/hosted/voice/transcribe", headers=headers, content=audio).json() == {
        "transcript": "MS angle rate ninety", "language": "hi", "source": "owner_uploaded_voice", "review_required": True}
    assert calls == [(audio, "voice.ogg")]
    assert hosted.client.post("/hosted/voice/transcribe", headers=headers, content=b"not audio").status_code == 415
    assert hosted.client.post("/hosted/voice/transcribe", headers={**A, "content-type": "text/plain"}, content=b"x").status_code == 415
    assert hosted.client.post("/hosted/voice/transcribe", headers=headers, content=b"x" * (providers.VOICE_LIMIT + 1)).status_code == 413
    assert calls == [(audio, "voice.ogg")]


def test_hosted_market_is_one_cached_benchmark_and_requires_workspace(hosted, monkeypatch):
    from api import hosted_provider_routes as providers
    from agent.tools import market_tools
    from shared.models import ToolResult
    monkeypatch.setenv("COMMODITY_PRICE_API_KEY", "inert-test-key")
    monkeypatch.setattr(providers, "_market_result", None)
    monkeypatch.setattr(providers, "_day", "")
    calls = []
    def lookup(args, _ctx):
        calls.append(args.symbol)
        return ToolResult(ok=True, data={"symbol": "HRC-STEEL", "rate": "100", "unit": "t", "currency": "USD",
                                         "as_of": "2026-12-15T00:00:00Z", "source": "CommodityPriceAPI",
                                         "rs_per_kg": "10", "note": "benchmark only"})
    monkeypatch.setattr(market_tools, "market_price", lookup)
    assert hosted.client.get("/hosted/market").status_code == 403
    assert hosted.client.get("/hosted/market", headers=A).json()["symbol"] == "HRC-STEEL"
    assert hosted.client.get("/hosted/market", headers=B).json()["symbol"] == "HRC-STEEL"
    assert calls == ["HRC-STEEL"]


def test_c9_allowlist_is_exactly_the_audited_read_only_set():
    samples = list(_route_samples())
    allowed = {(m, t) for m, _s, t in samples if wc.hosted_route(m, _s) is not None}
    assert allowed == AUDITED_READ_ONLY | set(AUDITED_AUTH) | AUDITED_CONTACTS | AUDITED_DECIDE | set(AUDITED_JOBS) | set(AUDITED_PROVIDERS)
    for m, s, t in samples:  # every audited read route needs READ in a workspace; /health is public
        access = wc.route_access(m, s)
        if (m, t) in AUDITED_DECIDE:
            assert access == wc.WORKSPACE_DECIDE, (m, t)
        elif (m, t) in AUDITED_JOBS or (m, t) in AUDITED_PROVIDERS:
            capability = (AUDITED_JOBS | AUDITED_PROVIDERS)[(m, t)]
            assert access == wc.RouteAccess(wc.WORKSPACE, capability), (m, t)
        elif (m, t) in AUDITED_AUTH:
            assert access.kind == AUDITED_AUTH[(m, t)] and access.capability is None, (m, t)
        elif (m, t) in AUDITED_CONTACTS:
            assert access == wc.WORKSPACE_CONFIGURE, (m, t)
        elif (m, t) == ("GET", "/health"):
            assert access == wc.PUBLIC_ACCESS
        elif (m, t) in AUDITED_READ_ONLY:
            assert access == wc.WORKSPACE_READ, (m, t)
    assert MUST_BE_REFUSED <= {(m, t) for m, _s, t in samples}  # every refused route really exists in the app
    assert not (MUST_BE_REFUSED & allowed)
    for m, t in MUST_BE_REFUSED:
        assert wc.hosted_route(m, t.replace("{", "").replace("}", "")) is None, (m, t)


def test_c9_audited_routes_never_write_even_on_settlement_capable_data(monkeypatch):
    from api import approvals
    base = make_runtime().a
    _settlement_states(base)
    before = _snapshot(base)
    for fn in ("settle_run", "_settle_quietly", "decide"):
        monkeypatch.setattr(approvals, fn, lambda *a, **kw: pytest.fail(f"settlement path reached: {fn}"))
    monkeypatch.setattr(whatsapp, "_send", lambda *a, **kw: pytest.fail("delivery reached"))
    spy = WriteTripwire(base)
    with pytest.raises(AssertionError):  # the tripwire bites (so a silent pass below means no write was tried)
        spy.save_run(base.list_runs()[0])
    spy.writes.clear()
    h = _hosted_with(monkeypatch, spy)
    paths = ["/health", "/rates", "/parties", "/enquiries", "/enquiries/enq_same/result",
             "/enquiries/enq_same/price?p=100", "/runs", "/runs/run_wait/steps", "/runs/run_wait2/steps",
             "/owner/outbox", "/settings", "/alerts", "/approvals", "/approvals?status=approved", "/quotes"]
    try:
        c = TestClient(main.app, raise_server_exceptions=False)
        got = {p: c.get(p, headers=A) for p in paths}
    finally:
        wc.deactivate_hosted(main.app)
        h.runtime.close()
    for p, r in got.items():
        assert r.status_code in (200, 409), (p, r.status_code)  # 409: enq_same is not costed (a read answer)
    assert spy.writes == [] and spy.reads  # reads happened; nothing tried to write
    assert _snapshot(base) == before
    runs = {r["id"]: r for r in got["/runs"].json()}
    assert runs["run_wait"]["status"] == "waiting_approval" and runs["run_wait2"]["status"] == "waiting_approval"
    assert runs["run_wait"]["final_text"] == "Waiting for your approval of 2 messages."  # not reconciled on read
    quotes = {q["id"]: q for q in got["/quotes"].json()}
    assert quotes["appr_3"]["status"] == "expired" and base.get_approval("appr_3").status.value == "pending"
    assert base.get_approval("appr_2").delivery_status.value == "sending"  # no recovery on read


def test_c9_settlement_and_recovery_routes_are_refused_before_their_paths(monkeypatch):
    from api import approvals
    base = make_runtime().a
    _settlement_states(base)
    before = _snapshot(base)
    reached = []
    for fn in ("settle_run", "_settle_quietly", "decide"):
        monkeypatch.setattr(approvals, fn, lambda *a, _fn=fn, **kw: reached.append(_fn))
    for fn in ("contact_for", "bind", "click_to_chat_url"):
        monkeypatch.setattr(manual, fn, lambda *a, _fn=fn, **kw: reached.append(_fn))
    monkeypatch.setattr(whatsapp, "decide_rate", lambda *a, **kw: reached.append("decide_rate"))
    spy = WriteTripwire(base)
    h = _hosted_with(monkeypatch, spy)
    calls = [("POST", "/approvals/appr_3/decide", {"approved": True}),
             ("POST", "/approvals/appr_1/whatsapp-link", {}), ("POST", "/approvals/appr_1/manual-sent", {}),
             ("POST", "/approvals/appr_2/decide", {"approved": False}),
             ("POST", "/rates/rate_1/confirm", {}), ("POST", "/rates/rate_1/reject", {})]
    try:
        c = TestClient(main.app, raise_server_exceptions=False)
        got = [(m, p, c.request(m, p, headers=A, json=b)) for m, p, b in calls]
    finally:
        wc.deactivate_hosted(main.app)
        h.runtime.close()
    for m, p, r in got:
        assert r.status_code == 403 and r.json() == {"detail": wc.NOT_IN_HOSTED}, (m, p)
    assert reached == [] and spy.reads == [] and spy.writes == []  # refused before the store was even read
    assert h.stores.calls == [] and _snapshot(base) == before  # no workspace store was resolved for them


# ================================================================ C3 (review 3): already-provisioned workspaces only
class FakeInspector:
    """Inspector double: catalogue answers for one PostgreSQL database. Records every call; has no write methods."""

    def __init__(self, schemas):
        self.schemas, self.calls = schemas, []  # {schema: {table: (columns, checks)}}

    def has_schema(self, name):
        self.calls.append(("has_schema", name))
        return name in self.schemas

    def get_table_names(self, schema=None):
        self.calls.append(("get_table_names", schema))
        return list(self.schemas.get(schema, {}))

    def get_columns(self, table, schema=None):
        self.calls.append(("get_columns", schema))
        return [{"name": c} for c in self.schemas[schema][table][0]]

    def get_check_constraints(self, table, schema=None):
        self.calls.append(("get_check_constraints", schema))
        return [{"name": n} for n in self.schemas[schema][table][1]]


def _complete_tables():
    from sqlalchemy import CheckConstraint
    from api.store_sql import workspace_tables  # 5.7: a complete HOSTED workspace includes the hosted tables
    return {name: ([c.name for c in t.columns], [c.name for c in t.constraints if isinstance(c, CheckConstraint)])
            for name, t in workspace_tables().items()}


def _layout(case):
    full = _complete_tables()
    if case == "nonexistent_schema":
        return {}
    if case == "empty_schema":
        return {SCHEMA_A.name: {}}
    if case == "missing_one_table":
        return {SCHEMA_A.name: {k: v for k, v in full.items() if k != "approval_deliveries"}}
    if case == "missing_column":
        cols, checks = full["agent_runs"]
        return {SCHEMA_A.name: {**full, "agent_runs": ([c for c in cols if c != "final_text"], checks)}}
    if case == "missing_check":
        cols, _checks = full["rates"]
        return {SCHEMA_A.name: {**full, "rates": (cols, [])}}
    if case == "only_another_workspace_complete":
        return {SCHEMA_B.name: full, SCHEMA_A.name: {}}
    assert case == "complete"
    return {SCHEMA_A.name: full}


@pytest.fixture
def inspector(monkeypatch):
    import api.store_sql as store_sql
    holder = SimpleNamespace(fake=None)

    def fake_inspect(engine):
        return holder.fake
    monkeypatch.setattr(wc, "sa_inspect", fake_inspect)
    monkeypatch.setattr(store_sql, "inspect", fake_inspect)  # the check_schema() step, same double
    return holder


INCOMPLETE = ["nonexistent_schema", "empty_schema", "missing_one_table", "missing_column", "missing_check",
              "only_another_workspace_complete"]


@pytest.mark.parametrize("case", INCOMPLETE)
def test_c3_a_missing_incomplete_or_incompatible_workspace_is_refused_and_never_created(inspector, case,
                                                                                       placeholder_engines,
                                                                                       monkeypatch):
    rt, _ad = placeholder_engines
    from api.store_sql import metadata
    monkeypatch.setattr(metadata, "create_all", lambda *a, **kw: pytest.fail("create_all at request time"))
    monkeypatch.setattr(SqlStore, "_initialise_in", lambda *a, **kw: pytest.fail("initialised at request time"))
    monkeypatch.setattr(SqlStore, "_seed_in", lambda *a, **kw: pytest.fail("seeded at request time"))
    inspector.fake = FakeInspector(_layout(case))
    res = wc.SqlStoreResolver(rt)  # the PRODUCTION default verification
    for _ in range(2):  # a refusal is not cached as "verified"
        with pytest.raises(wc.WorkspaceUnavailable) as e:
            res.store_for(record("wsA", SCHEMA_A, OWNER_A))
        assert SCHEMA_A.name not in str(e.value) and "table" not in str(e.value)
    assert all(schema == SCHEMA_A.name for _name, schema in inspector.fake.calls)  # only ever the named schema
    assert rt.pool.checkedout() == 0


def test_c3_a_complete_compatible_workspace_is_accepted_once(inspector, placeholder_engines):
    rt, _ad = placeholder_engines
    inspector.fake = FakeInspector(_layout("complete"))
    res = wc.SqlStoreResolver(rt)
    s1 = res.store_for(record("wsA", SCHEMA_A, OWNER_A))
    n = len(inspector.fake.calls)
    s2 = res.store_for(record("wsA", SCHEMA_A, OWNER_A))
    assert type(s1) is SqlStore and s1.workspace == SCHEMA_A and s1 is not s2
    assert len(inspector.fake.calls) == n  # cached per process (documented limitation until migrations)
    assert ("has_schema", SCHEMA_A.name) in inspector.fake.calls


def test_c3_an_incomplete_workspace_answers_503_through_the_real_app(inspector, placeholder_engines, monkeypatch):
    rt, _ad = placeholder_engines
    inspector.fake = FakeInspector(_layout("missing_one_table"))
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    h = make_runtime()
    runtime = wc.HostedRuntime(membership=h.membership, directory=h.directory, stores=wc.SqlStoreResolver(rt))
    wc.activate_hosted(main.app, runtime)
    try:
        r = TestClient(main.app, raise_server_exceptions=False).get("/parties", headers=A)
    finally:
        wc.deactivate_hosted(main.app)
    assert r.status_code == 503 and r.json() == {"detail": wc.WORKSPACE_UNAVAILABLE}


# ================================================================ review 4: remaining boundaries, pinned
def test_boundaries_remain_closed_and_documented():
    import inspect as pyinspect
    src = pyinspect.getsource(wc)
    assert wc.HOSTED_ACTIVATION_ENABLED is False and "HOSTED_ACTIVATION_ENABLED = False" in src
    with pytest.raises(wc.HostedModeUnavailable):
        wc.refuse_hosted_startup()
    reqs = " ".join(wc.HOSTED_ACTIVATION_REQUIREMENTS)
    assert "TEMPORARY" in reqs and "not sufficient" in reqs
    assert "KNOWN LIMITATION" in wc.SqlStoreResolver.__doc__ and "migration" in wc.SqlStoreResolver.__doc__
    params = pyinspect.signature(wc.SqlStoreResolver).parameters
    assert "admin" not in " ".join(params)  # the only engine it accepts is the runtime one (role-checked)


# ================================================================ C11: no stray state
def test_c11_no_test_leaves_hosted_state_behind():
    assert wc.active_runtime(main.app) is None and wc.current_scope() is None
    assert wc.execution_mode() is wc.ExecutionMode.LOCAL
    _ = contextvars  # imported for readers: the scope is a ContextVar


def test_settings_put_is_owner_only_and_roundtrips(hosted):
    """Parity: PUT /settings is DECIDE-admitted; the owner saves, a member is refused, GET reflects the save."""
    before = hosted.client.get("/settings", headers=A)
    assert before.status_code == 200
    # price_move_threshold_pct is not a costing field, so no re-cost runs (the seeded rates are stale by now);
    # it proves admission, owner-only authorization and the roundtrip. Costing-field recost is covered by the
    # local settings tests (api/tests/test_api.py / smoke) with fresh rates.
    r = hosted.client.put("/settings", headers=A, json={"price_move_threshold_pct": "0.07"})
    assert r.status_code == 200 and r.json()["price_move_threshold_pct"] == "0.07"
    assert hosted.client.get("/settings", headers=A).json()["price_move_threshold_pct"] == "0.07"
    # B is wsB's owner in this fixture; demote A's principal to member to prove DECIDE refuses members.
    orig_resolve = hosted.membership.resolve
    def member_resolve(request):
        ref = orig_resolve(request)
        return member_ref(ref.workspace_id, role=wc.MEMBER) if ref else None
    hosted.membership.resolve = member_resolve
    assert hosted.client.put("/settings", headers=A, json={"price_move_threshold_pct": "0.09"}).status_code == 403
    assert hosted.client.get("/settings", headers=A).status_code == 403  # DECIDE read too
    hosted.membership.resolve = orig_resolve
    assert hosted.client.get("/settings", headers=A).json()["price_move_threshold_pct"] == "0.07"


def test_recipes_list_is_owner_only(hosted):
    """GET /hosted/recipes is DECIDE: the workspace owner lists the recipe book; a member is refused (403)."""
    r = hosted.client.get("/hosted/recipes", headers=A)
    assert r.status_code == 200 and isinstance(r.json(), list)
    orig_resolve = hosted.membership.resolve
    def member_resolve(request):
        ref = orig_resolve(request)
        return member_ref(ref.workspace_id, role=wc.MEMBER) if ref else None
    hosted.membership.resolve = member_resolve
    try:
        assert hosted.client.get("/hosted/recipes", headers=A).status_code == 403
        assert hosted.client.post("/hosted/recipes", headers=A, json={
            "product": "gate frame", "material": "MS angle", "kg_per_piece": "1.2",
            "conversion_cost_per_piece": "40"}).status_code == 403
    finally:
        hosted.membership.resolve = orig_resolve
    # Owner reaches the handler (the stand-in runtime has no SessionAuth authenticator, so the write itself
    # answers 503 here; the authorized_write path is the same one the hosted rate routes use in production).
    assert hosted.client.post("/hosted/recipes", headers=A, json={
        "product": "gate frame", "material": "MS angle", "kg_per_piece": "1.2",
        "conversion_cost_per_piece": "40"}).status_code == 503
