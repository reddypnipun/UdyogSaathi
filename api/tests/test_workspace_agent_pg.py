"""Batch 5.3c.2: the PRODUCTION agent (agent.loop.run_agent, the registered production tools, action_tools.draft_quote /
request_rates) running for two workspaces on REAL PostgreSQL schemas, each with its own trusted business identity.
OWNER: Tarang.

OPT-IN, exactly like the 5.3a / 5.3c.1 suites (the same validated targets and fixtures, reused from
test_workspace_storage_pg): TEST_POSTGRES_URL enables the DIRECT target; TEST_PGBOUNCER_ENABLED=1 adds the POOLED
targets. Never DATABASE_URL, .env or any provider.

System under test (production code only): run_agent and its tools, agent.business_identity (binding, accessor,
run_with_business_identity), api.workspace_context (HostedRuntime.open_scope, SqlStoreResolver,
verify_workspace_complete, workspace_scope), SqlStore.for_workspace on the shared runtime engine.
Test doubles, and only these: FakeLLM (scripted model turns; MeetLLM adds a bounded barrier), a token ->
workspace MembershipResolver and a dict WorkspaceDirectory (5.4 authentication and the control plane stand in).

The controlled hosted invocation (hosted_agent_run below) is what a future production hosted entry point must do:
resolve the workspace from a trusted record, open its scope, build the BusinessIdentity from THAT record, and start
run_agent only through run_with_business_identity (which refuses to start without a usable name). Hosted activation
stays closed (wc.HOSTED_ACTIVATION_ENABLED is never patched here; no app, route or process_event is involved).
STORAGE_MODE=hosted and sentinel UNIT_NAME / OWNER_PHONE values are set for every test: neither sentinel may appear
anywhere a workspace's identity is required.

Coverage kinds, never conflated: direct = a real restricted login; pooled = PgBouncer with SET LOCAL ROLE
(SIMULATED privileges, not pooled authentication of a restricted role).

Workers: every thread that runs an agent here is an OwnedWorker, registered through workspace_poc.start_worker AND in
this module's _OWNED list. Every wait is bounded; a timed-out result or join is never taken as termination, and no
thread is ever killed. Connection-pool timeouts bound waiting for a connection, not statement execution.
  * Per test: the fixture stops and joins its workers (bounded); one still alive fails the test, by name, and stays
    registered. The next test refuses to start while any owned worker from an earlier test is alive.
  * Module teardown (the reused, unchanged environment fixtures in test_workspace_storage_pg / workspace_poc run their
    finalizers whatever earlier teardowns raised): direct_env disposes its admin and runtime engines, then
    tracker.drop_all(), then the bootstrap engine; pooled_env disposes its engines, then pooled_environment disposes
    none, runs tracker.drop_all(), disposes its admin engine. So:
      - tracked schema and role drops are refused while ANY registered worker is alive (PooledTracker._require_quiet,
        bounded quiesce) and reported as "cleanup deferred" by the environment's own assertion;
      - RUNTIME engine disposal is refused here: _guard_runtime_disposal() wraps dispose() on every runtime engine
        of an environment this module uses. While an owned worker is alive (after a bounded wait) the engine is NOT
        disposed and a RuntimeWarning names the workers; once none is alive it disposes normally. Agent workers use
        only runtime engines (provisioning and snapshots run on the main thread).
"""
from __future__ import annotations

import os
import queue
import threading
import time
import warnings
from concurrent.futures import Future
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text

import agent.llm
import api.store_sql as sq
import api.workspace_context as wc
import api.workspace_storage as wsg
from agent import business_identity as bi
from agent.llm import FakeLLM
from agent.loop import run_agent
from agent.registry import build_registry
from agent.tests.test_business_identity import (DATA, NAMES, MeetLLM, quote_event, quote_script, rates_event,
                                                rates_script, workspace_enquiry, workspace_parties)
from api.store_sql import SEED, SqlStore, WorkspaceSchema
from api.tests import workspace_poc as poc
from api.tests.test_workspace_context import DictDirectory, TokenMembership
from api.tests.test_workspace_integration_pg import Audit, _tripwires
# the accepted 5.3a environments (module-scoped here: this module gets its own restricted role and tracker)
from api.tests.test_workspace_storage_pg import direct_env, pg, pooled_env  # noqa: F401
from shared.models import StepType

# Database tests are opt-in (marked one by one: the two guard / boundary tests at the end need no database).
needs_db = pytest.mark.skipif(not (os.environ.get(poc.ENV_VAR) or "").strip(),
                              reason="opt-in: needs TEST_POSTGRES_URL (and TEST_PGBOUNCER_ENABLED=1 for pooled)")

SENTINEL_UNIT = "Global Sentinel Fabricators"
SENTINEL_OWNER = "910000009999"
OWNER = {"A": "910000001111", "B": "910000002222", "C": "910000003333"}
BYSTANDER_NAME = "Gamma Bystander Works"
TOKENS = {"token-a": "wsA", "token-b": "wsB", "token-c": "wsC", "token-nameless": "wsNameless",
          "token-a-missing": "wsAMissing", "token-a-invalid": "wsAInvalid"}
TOKEN = {"A": "token-a", "B": "token-b"}
AGENT_TARGETS = ["direct", "four", "single"]  # four_null adds no identity coverage beyond 5.3c.1's NullPool runs
WAIT = 120.0  # every wait on a worker is bounded by this


# ================================================================ workspaces (tracked, provisioned once per environment)
_WS: dict = {}


def _provision(pg_) -> WorkspaceSchema:
    ws = WorkspaceSchema(pg_.tracker.new_schema())  # generated + recorded by the tracker; dropped by env cleanup
    wsg.provision_workspace_schema(pg_.admin, ws, runtime_role=pg_.role, seed_path=SEED)
    return ws


def _fill(store, w: str) -> None:
    """Setup only (not the SUT): workspace w's parties (same ids in A and B, different names) and enquiry enq_1, on
    the runtime engine. Parties go through the store's own mapped write connection (no add_party in AgentStore)."""
    with store._write() as c:
        for p in workspace_parties(w):
            c.execute(sq.parties.insert().values(**sq._values(p)))
    store.add_enquiry(workspace_enquiry(w))


def _workspaces(pg_) -> SimpleNamespace:
    key = id(pg_.env)
    got = _WS.get(key)
    if got is not None and got.env is pg_.env:
        return got
    a, b, c = _provision(pg_), _provision(pg_), _provision(pg_)
    _fill(SqlStore.for_workspace(pg_.runtime, a, owner_phone=OWNER["A"]), "A")
    _fill(SqlStore.for_workspace(pg_.runtime, b, owner_phone=OWNER["B"]), "B")
    _fill(SqlStore.for_workspace(pg_.runtime, c, owner_phone=OWNER["C"]), "A")  # bystander: A's ids, never run
    got = _WS[key] = SimpleNamespace(env=pg_.env, A=a, B=b, C=c)
    return got


def _records(ws) -> dict:
    cfg = lambda w, name: wc.WorkspaceConfig(owner_phone=OWNER[w], unit_name=name)  # noqa: E731
    return {"wsA": wc.WorkspaceRecord("wsA", ws.A, cfg("A", NAMES["A"])),
            "wsB": wc.WorkspaceRecord("wsB", ws.B, cfg("B", NAMES["B"])),
            "wsC": wc.WorkspaceRecord("wsC", ws.C, cfg("C", BYSTANDER_NAME)),
            # the bystander's schema with NO business name: a run for it must never start
            "wsNameless": wc.WorkspaceRecord("wsNameless", ws.C, cfg("C", None)),
            # workspace A's OWN schema with a missing / an invalid name: refused runs must leave A unchanged
            "wsAMissing": wc.WorkspaceRecord("wsAMissing", ws.A, cfg("A", "   ")),
            "wsAInvalid": wc.WorkspaceRecord("wsAInvalid", ws.A, cfg("A", "Alpha\nFabricators"))}


def _snapshot(pg_, schema: WorkspaceSchema) -> str:
    return repr(poc.snapshot(pg_.engine, schema.name))  # bootstrap direct engine, read-only, full content


# ================================================================ owned workers
_OWNED: list = []  # every OwnedWorker this module ever started (dead ones are harmless)
_OWNED_LOCK = threading.Lock()
DISPOSAL_QUIESCE_S = 60.0  # bounded wait for owned workers before a runtime engine may be disposed
DISPOSAL_REFUSED: list = []  # (engine name, worker names) for every refused disposal: diagnostics, never cleared here


def live_owned_workers() -> list:
    with _OWNED_LOCK:
        return [w for w in _OWNED if w.thread.is_alive()]


def quiesce_owned_workers(timeout: float) -> list:
    """Bounded: join every live owned worker within ONE overall deadline. Returns those still alive (a join that timed
    out proves nothing about the worker's database work)."""
    deadline = time.monotonic() + max(0.0, timeout)
    for w in live_owned_workers():
        w.thread.join(max(0.0, deadline - time.monotonic()))
    return live_owned_workers()


def _guard_runtime_disposal(env, quiesce_s: float = DISPOSAL_QUIESCE_S) -> None:
    """Wrap dispose() on each runtime engine of `env` (idempotent): refused while an owned worker is alive (after a
    bounded wait), with a RuntimeWarning naming the workers and the engine; otherwise the original dispose()."""
    for name, engine in env.runtimes.items():
        if getattr(engine, "_agent53c2_guarded", False):
            continue
        original = engine.dispose

        def guarded(*args, _orig=original, _name=name, **kwargs):
            alive = quiesce_owned_workers(quiesce_s)
            if alive:
                names = sorted(w.name for w in alive)
                DISPOSAL_REFUSED.append((_name, names))
                warnings.warn(f"runtime engine {_name!r} NOT disposed: owned agent worker(s) still running {names}; "
                              "tracked schema/role cleanup will refuse while they are alive", RuntimeWarning,
                              stacklevel=2)
                return None
            return _orig(*args, **kwargs)
        engine.dispose = guarded
        engine._agent53c2_guarded = True


class OwnedWorker:
    """ONE registered thread (workspace_poc.start_worker: tracked cleanup refuses to drop anything while it is alive;
    also in this module's _OWNED, which gates runtime-engine disposal) that runs submitted jobs in order. It never
    inherits a context: every job establishes its own boundary. It exits on stop() or after IDLE_LIMIT seconds
    without work, so it can never wait for work forever (a job blocked in the database ends only when the job does)."""
    IDLE_LIMIT = 300.0

    def __init__(self, name: str):
        self.name, self._q = name, queue.Queue()
        self.thread = poc.start_worker(self._loop, name=name)
        with _OWNED_LOCK:
            _OWNED.append(self)

    def _loop(self) -> None:
        while True:
            try:
                item = self._q.get(timeout=self.IDLE_LIMIT)
            except queue.Empty:
                return
            if item is None:
                return
            fut, fn, args = item
            if not fut.set_running_or_notify_cancel():
                continue
            try:
                fut.set_result(fn(*args))
            except BaseException as e:  # noqa: BLE001 - handed to the waiting test, never swallowed
                fut.set_exception(e)

    def submit(self, fn, *args) -> Future:
        fut: Future = Future()
        self._q.put((fut, fn, args))
        return fut

    def call(self, fn, *args, timeout: float = WAIT):
        return self.submit(fn, *args).result(timeout)  # a timeout fails the test; the worker stays registered

    def stop(self, timeout: float = WAIT) -> bool:
        """True if the thread has ended. Joining is bounded; an unfinished job is NOT assumed to have stopped."""
        self._q.put(None)
        self.thread.join(timeout)
        return not self.thread.is_alive()


# ================================================================ the controlled hosted invocation
def _open(runtime: wc.HostedRuntime, token: str) -> wc.WorkspaceScope:
    request = wc.HostedRequest("POST", "/internal/agent-run", ((b"authorization", f"Bearer {token}".encode()),))
    return runtime.open_scope(request)  # membership -> trusted directory record -> production SqlStoreResolver


def _result(run, scope) -> dict:
    """Called AFTER the scope block and the identity binding have ended: what is left in this thread must be nothing."""
    return {"run": run, "thread": threading.get_ident(), "owner": scope.store.settings().owner_phone,
            "identity_after": bi.current_identity(), "scope_after": wc.current_scope()}


def hosted_agent_run(runtime: wc.HostedRuntime, token: str, event, llm) -> dict:
    """THE INTENDED hosted invocation: trusted record -> its workspace scope and store -> the identity built FROM THAT
    SAME RECORD (workspace key = the scope's schema, name = the record's unit name) -> run_agent, started only through
    run_with_business_identity. The identity and the store come from one scope, and that is checked before starting."""
    scope = _open(runtime, token)
    try:
        with wc.workspace_scope(scope):
            identity = bi.BusinessIdentity(workspace=scope.schema.name, unit_name=scope.config.unit_name)
            if identity.workspace != bi.store_workspace(scope.store):
                raise RuntimeError("refused: the identity and the store do not belong to one workspace")
            run = bi.run_with_business_identity(identity, run_agent, event, scope.store, llm, build_registry())
    finally:
        scope.close()
    return _result(run, scope)


def unbound_negative_control_run(runtime: wc.HostedRuntime, token: str, event, llm) -> dict:
    """NOT the intended invocation: a DELIBERATE negative control that runs the agent in a workspace scope with NO
    identity bound. It shows that the tools refuse at the point of drafting; it does NOT show that nothing was written
    (the run, its steps, the costing result and owner messages are written before the refusal)."""
    scope = _open(runtime, token)
    try:
        with wc.workspace_scope(scope):
            run = run_agent(event, scope.store, llm, build_registry())
    finally:
        scope.close()
    return _result(run, scope)


def mismatched_negative_control_run(runtime: wc.HostedRuntime, token: str, wrong: bi.BusinessIdentity, event,
                                    llm) -> dict:
    """NOT the intended invocation: a DELIBERATE negative control binding another workspace's identity to this
    workspace's real store (hosted_agent_run can never build this pair). The tools must refuse it (MISMATCH)."""
    scope = _open(runtime, token)
    try:
        with wc.workspace_scope(scope):
            run = bi.run_with_business_identity(wrong, run_agent, event, scope.store, llm, build_registry())
    finally:
        scope.close()
    return _result(run, scope)


def _context_now() -> tuple:
    return bi.current_identity(), wc.current_scope()


@pytest.fixture
def agent_env(pg, monkeypatch):
    stragglers = live_owned_workers()
    if stragglers:  # never start new database work while an earlier test's worker may still be running
        pytest.fail(f"refused to start: owned worker(s) from an earlier test still running "
                    f"{sorted(w.name for w in stragglers)}")
    _guard_runtime_disposal(pg.env)  # before any worker exists: the env's runtime engines are never disposed under one
    ws = _workspaces(pg)
    assert wc.HOSTED_ACTIVATION_ENABLED is False  # never patched in this module
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setenv("UNIT_NAME", SENTINEL_UNIT)
    monkeypatch.setenv("OWNER_PHONE", SENTINEL_OWNER)
    _tripwires(monkeypatch)  # WhatsApp sends, outbound HTTP, approvals.decide / settlement, manual links, local store

    def no_provider(*_a, **_kw):
        raise AssertionError("a real model provider was constructed during an agent integration test")
    monkeypatch.setattr(agent.llm.GeminiLLM, "__init__", no_provider)
    runtime = wc.HostedRuntime(membership=TokenMembership(TOKENS), directory=DictDirectory(_records(ws)),
                               stores=wc.SqlStoreResolver(pg.runtime))
    bystander = _snapshot(pg, ws.C)
    workers: list = []

    def new_worker(label: str) -> OwnedWorker:
        w = OwnedWorker(f"agent53c2-{label}")
        workers.append(w)
        return w
    with Audit(pg.runtime) as audit:
        try:
            yield SimpleNamespace(pg=pg, ws=ws, runtime=runtime, audit=audit, worker=new_worker,
                                  store=lambda w: SqlStore.for_workspace(pg.runtime, getattr(ws, w),
                                                                         owner_phone=OWNER.get(w, "")))
        finally:
            alive = [w.name for w in workers if not w.stop()]
            runtime.close()
    assert not alive, f"refused: worker(s) still running after their test: {alive} (tracked cleanup will refuse)"
    assert audit.out == 0 and bi.current_identity() is None and wc.current_scope() is None
    assert wc.HOSTED_ACTIVATION_ENABLED is False
    assert _snapshot(pg, ws.C) == bystander  # the bystander workspace never changed


# ================================================================ assertions
def _approvals(store, run) -> list:
    return [a for a in store.list_approvals() if a.run_id == run.id]


def _check_run(env, w: str, got: dict, kind: str) -> None:
    """One run's output in workspace w: its trusted name and data only, stored in w's schema, nothing sent."""
    other = "B" if w == "A" else "A"
    run = got["run"]
    assert run.status == "waiting_approval", (w, kind, run.status)
    assert got["identity_after"] is None and got["scope_after"] is None  # restored in the worker after the run
    assert got["owner"] == OWNER[w] != SENTINEL_OWNER  # the trusted record's owner, never OWNER_PHONE
    store = env.store(w)
    (saved,) = [r for r in store.list_runs() if r.id == run.id]
    assert saved.event_id == (quote_event(w) if kind == "quote" else rates_event(w)).id  # this schema's run
    approvals = _approvals(store, run)
    if kind == "quote":
        (a,) = approvals
        assert a.action == "send_quote" and a.to_party_id == "p_buyer"
        assert a.preview_text.startswith(f"Namaste {DATA[w]['buyer']} ji. Quotation from {NAMES[w]}:\n")
        assert f" x {DATA[w]['qty']} pcs @ " in a.preview_text  # enq_1 read from THIS schema (same id in both)
    else:
        assert sorted(a.to_party_id for a in approvals) == ["p_sup", "s_sharma"]
        assert all(a.action == "request_rates" and a.preview_text.endswith(f"Dhanyavaad, {NAMES[w]}.")
                   for a in approvals)
        assert any(a.preview_text.startswith(f"Namaste {DATA[w]['supplier']} ji.") for a in approvals)
    for a in approvals:
        assert a.status.value == "pending" and NAMES[other] not in a.preview_text
        assert SENTINEL_UNIT not in a.preview_text and DATA[other]["buyer"] not in a.preview_text
    steps = " ".join(f"{s.summary} {s.payload}" for s in store.steps_for(run.id))
    assert NAMES[other] not in steps and SENTINEL_UNIT not in steps


def _check_schemas(env) -> None:
    """Every workspace's name appears only in its own schema; the sentinel and the bystander's name nowhere."""
    snaps = {w: _snapshot(env.pg, getattr(env.ws, w)) for w in "ABC"}
    for w in "AB":
        other = "B" if w == "A" else "A"
        assert NAMES[other] not in snaps[w] and DATA[other]["buyer"] not in snaps[w], w
    for w in "ABC":
        assert SENTINEL_UNIT not in snaps[w] and SENTINEL_OWNER not in snaps[w] and BYSTANDER_NAME not in snaps[w]
    assert NAMES["A"] not in snaps["C"] and NAMES["B"] not in snaps["C"]


# ================================================================ tests
@needs_db
@pytest.mark.parametrize("pg", AGENT_TARGETS, indirect=True)
def test_ag_one_reused_worker_drafts_for_each_workspace_with_its_own_identity(agent_env):
    """Sequential worker reuse: ONE owned thread runs A quote, B quote, B rates, A rates. Each run is established by
    the hosted invocation; between runs the worker holds no identity and no workspace scope."""
    worker = agent_env.worker("seq")
    tid = worker.call(threading.get_ident)
    for w, kind in (("A", "quote"), ("B", "quote"), ("B", "rates"), ("A", "rates")):
        assert worker.call(_context_now) == (None, None)
        llm = FakeLLM(quote_script() if kind == "quote" else rates_script())
        ev = quote_event(w) if kind == "quote" else rates_event(w)
        got = worker.call(hosted_agent_run, agent_env.runtime, TOKEN[w], ev, llm)
        assert got["thread"] == tid
        _check_run(agent_env, w, got, kind)
        assert agent_env.audit.out == 0  # nothing held between runs
    assert worker.call(_context_now) == (None, None)
    _check_schemas(agent_env)


@needs_db
@pytest.mark.parametrize("pg", AGENT_TARGETS, indirect=True)
def test_ag_overlapping_runs_in_two_workspaces_never_share_identity_or_data(agent_env):
    """Two owned workers, one per workspace. MeetLLM makes both runs wait at a bounded barrier while each is inside
    run_agent with its identity bound (quote: just before draft_quote; rates: at the first model turn), so the runs
    provably overlap; then each must produce only its own workspace's output."""
    workers = {w: agent_env.worker(f"par-{w}") for w in "AB"}
    for kind, at in (("quote", 3), ("rates", 1)):
        barrier = threading.Barrier(2)
        futs = {}
        for w in "AB":
            llm = MeetLLM(quote_script() if kind == "quote" else rates_script(), barrier, at=at, timeout=60)
            ev = quote_event(w) if kind == "quote" else rates_event(w)
            futs[w] = workers[w].submit(hosted_agent_run, agent_env.runtime, TOKEN[w], ev, llm)
        got = {w: f.result(WAIT) for w, f in futs.items()}  # bounded; a timeout fails the test
        assert got["A"]["thread"] != got["B"]["thread"]
        for w in "AB":
            _check_run(agent_env, w, got[w], kind)
    assert agent_env.audit.out == 0 and agent_env.audit.peak >= 1
    _check_schemas(agent_env)


@needs_db
@pytest.mark.parametrize("pg", ["direct", "single"], indirect=True)
def test_ag_missing_identity_never_starts_and_negative_controls_draft_nothing(agent_env):
    worker = agent_env.worker("neg")
    # 1. THE INTENDED invocation with a missing / blank / invalid trusted name: refused BEFORE run_agent. The TARGET
    #    workspace's full content is unchanged (A's own schema for wsAMissing / wsAInvalid; the bystander's for
    #    wsNameless, also checked by the fixture), and the model was never asked anything.
    for token, target in (("token-a-missing", "A"), ("token-a-invalid", "A"), ("token-nameless", "C")):
        before = _snapshot(agent_env.pg, getattr(agent_env.ws, target))
        llm = FakeLLM(quote_script())
        fut = worker.submit(hosted_agent_run, agent_env.runtime, token, quote_event("A"), llm)
        with pytest.raises(bi.BusinessIdentityUnavailable):
            fut.result(WAIT)
        assert llm.calls == [] and worker.call(_context_now) == (None, None)
        assert _snapshot(agent_env.pg, getattr(agent_env.ws, target)) == before, token
    store = agent_env.store("A")
    # 2. NEGATIVE CONTROL (not the intended invocation): A's real store with B's identity bound -> MISMATCH refusals
    wrong = bi.BusinessIdentity(workspace=agent_env.ws.B.name, unit_name=NAMES["B"])
    got = worker.call(mismatched_negative_control_run, agent_env.runtime, TOKEN["A"], wrong, rates_event("A"),
                      FakeLLM(rates_script()))
    run = got["run"]
    (res,) = [s for s in store.steps_for(run.id) if s.type == StepType.tool_result and s.name == "request_rates"]
    assert res.payload["error"] == bi.MISMATCH and _approvals(store, run) == []
    assert got["identity_after"] is None and got["scope_after"] is None
    # 3. NEGATIVE CONTROL (not the intended invocation): no identity bound at all. The tool refuses at drafting, but
    #    the run DID write earlier state (run, steps, costing): a tool refusal is not proof that nothing was written.
    got = worker.call(unbound_negative_control_run, agent_env.runtime, TOKEN["A"], quote_event("A"),
                      FakeLLM(quote_script()))
    run = got["run"]
    (res,) = [s for s in store.steps_for(run.id) if s.type == StepType.tool_result and s.name == "draft_quote"]
    assert res.payload["error"] == bi.UNBOUND_WORKSPACE
    assert _approvals(store, run) == [] and run.status != "waiting_approval"
    assert any(r.id == run.id for r in store.list_runs()) and store.steps_for(run.id)  # written before the refusal
    steps = " ".join(f"{s.summary} {s.payload}" for s in store.steps_for(run.id))
    assert SENTINEL_UNIT not in steps and NAMES["A"] not in steps
    # 4. the next intended run on the same worker is correct
    _check_run(agent_env, "B", worker.call(hosted_agent_run, agent_env.runtime, TOKEN["B"], rates_event("B"),
                                           FakeLLM(rates_script())), "rates")
    _check_schemas(agent_env)


class _Abort(BaseException):
    """Escapes run_agent (it handles Exception from the model): an unexpected failure in the middle of a run."""


class AbortLLM(FakeLLM):
    def chat(self, system, messages, tools):
        if len(self.calls) >= 1:  # after the first tool turn has run against the database
            raise _Abort("simulated failure inside a run")
        return super().chat(system, messages, tools)


@needs_db
@pytest.mark.parametrize("pg", ["direct", "four"], indirect=True)
def test_ag_an_exception_inside_a_run_restores_everything_and_the_worker_continues(agent_env):
    worker = agent_env.worker("exc")
    fut = worker.submit(hosted_agent_run, agent_env.runtime, TOKEN["A"], quote_event("A"), AbortLLM(quote_script()))
    with pytest.raises(_Abort):
        fut.result(WAIT)
    assert worker.call(_context_now) == (None, None)  # identity and scope restored in the worker
    assert agent_env.audit.out == 0  # no connection left checked out
    store = agent_env.store("A")
    aborted = next(r for r in store.list_runs() if r.event_id == quote_event("A").id and r.status == "running")
    assert _approvals(store, aborted) == []  # it stopped before draft_quote: nothing drafted
    for w in "BA":  # the same worker serves both workspaces correctly afterwards
        _check_run(agent_env, w, worker.call(hosted_agent_run, agent_env.runtime, TOKEN[w], rates_event(w),
                                             FakeLLM(rates_script())), "rates")
    _check_schemas(agent_env)


# ================================================================ database-free: worker guard and hosted entry points
def test_ag_runtime_disposal_and_tracked_cleanup_wait_for_owned_workers():
    """No database: a stand-in environment with one engine that never connects. While an owned worker is blocked,
    dispose() is refused (bounded wait, a warning naming the worker), the worker stays registered (so PooledTracker's
    quiesce reports it), and a timed-out stop() is not termination. Once the worker really ends, dispose() works."""
    from sqlalchemy import create_engine
    engine = create_engine("sqlite://")
    disposed: list = []
    event.listen(engine, "engine_disposed", lambda _e: disposed.append("main"))
    env = SimpleNamespace(runtimes={"main": engine})
    _guard_runtime_disposal(env, quiesce_s=0.2)
    _guard_runtime_disposal(env, quiesce_s=0.2)  # idempotent
    started, release = threading.Event(), threading.Event()
    w = OwnedWorker("agent53c2-guard-probe")
    refused_before = len(DISPOSAL_REFUSED)
    try:
        fut = w.submit(lambda: (started.set(), release.wait(30))[1])
        assert started.wait(10)
        with pytest.warns(RuntimeWarning, match="agent53c2-guard-probe"):
            assert engine.dispose() is None
        assert disposed == [] and DISPOSAL_REFUSED[refused_before:] == [("main", ["agent53c2-guard-probe"])]
        assert w.thread in poc.live_workers() and poc.quiesce_workers(0.1) >= 1  # tracked cleanup would refuse
        assert w.stop(timeout=0.2) is False  # a timed-out join is not termination
    finally:
        release.set()
    assert fut.result(10) is True and w.stop(10) is True and w not in live_owned_workers()
    engine.dispose()
    assert disposed == ["main"]


def test_ag_production_agent_and_approval_entry_points_stay_disabled_in_hosted_mode(monkeypatch):
    """No database: with STORAGE_MODE=hosted the production agent entry points refuse before touching anything, the
    approval decision and manual-send routes are not on the hosted allowlist, normal hosted startup refuses, and the
    activation gate is closed."""
    from api import approvals, deps
    from shared.models import AgentEvent, EventKind
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    assert wc.HOSTED_ACTIVATION_ENABLED is False
    ev = AgentEvent(id="ev_hosted", kind=EventKind.enquiry_created, enquiry_id="enq_1",
                    created_at=quote_event("A").created_at)
    for call in (lambda: deps.process_event(ev), deps.require_agent, deps.get_llm):
        with pytest.raises(wc.HostedOperationRefused):
            call()
    for method, path in (("POST", "/approvals/appr_1/decide"), ("POST", "/approvals/appr_1/whatsapp-link"),
                         ("POST", "/approvals/appr_1/manual-sent"), ("POST", "/simulate/message"),
                         ("POST", "/enquiries"), ("POST", "/webhook/whatsapp")):
        assert wc.hosted_route(method, path) is None, path  # 403 before any route code runs
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as refused:  # 5.7: the legacy decision refuses in hosted mode before any store
        approvals.decide("appr_1", True, "owner")
    assert refused.value.status_code == 403
    with pytest.raises(wc.HostedModeUnavailable):
        wc.refuse_hosted_startup()
    with pytest.raises(wc.HostedModeUnavailable):
        wc.activate_hosted(SimpleNamespace(state=SimpleNamespace()), None)


# ================================================================ driver, statements, backends; LAST
_IDLE_IN_TX = text("SELECT count(*) FROM pg_stat_activity WHERE datname = :d AND pid <> pg_backend_pid() "
                   "AND state LIKE 'idle in transaction%'")


@needs_db
def test_ag_zz_direct_runtime_audit_after_the_module(direct_env):
    assert direct_env.ddl.count > 0 and direct_env.ddl.violations == []  # no DDL from any agent run
    assert direct_env.driver_audit.checked > 0 and direct_env.driver_audit.violations == []
    rec = poc.StatementRecorder()
    rt = direct_env.runtimes["main"]
    rec.attach(rt)
    try:
        ws = _WS.get(id(direct_env))
        if ws is not None:
            s = wc.SqlStoreResolver(rt).store_for(wc.WorkspaceRecord("wsA", ws.A, wc.WorkspaceConfig()))
            assert s.get_party("p_buyer").name == DATA["A"]["buyer"]
    finally:
        event.remove(rt, "before_cursor_execute", rec._on_execute)
    assert rec.violations == []
    assert rt.pool.checkedout() == 0
    with direct_env.probe.connect() as c:
        assert c.execute(_IDLE_IN_TX, {"d": poc.ALLOWED_DATABASE}).scalar() == 0
    assert not poc.live_workers()


@needs_db
def test_ag_zz_pooled_audit_and_backend_hygiene_after_the_module(pooled_env):
    from api.tests.test_workspace_storage_pg import SWEEPS
    assert pooled_env.hygiene_before == {alias: [] for alias in SWEEPS}, pooled_env.hygiene_before
    assert pooled_env.ddl.violations == []
    assert pooled_env.recorder.count > 0 and pooled_env.recorder.violations == []
    assert pooled_env.driver_audit.checked > 0 and pooled_env.driver_audit.violations == []
    for name, e in pooled_env.runtimes.items():
        assert getattr(e.pool, "checkedout", lambda: 0)() == 0, name
    for alias, e in pooled_env.sweep_engines.items():
        rows = poc.backend_hygiene_sweep(e, poc.ALIAS_POOL_SIZE[alias])
        assert poc.hygiene_problems(rows, expected_search_path=pooled_env.expected_search_path,
                                    expected_backends=poc.ALIAS_POOL_SIZE[alias]) == [], alias
    with pooled_env.probe.connect() as c:
        assert c.execute(_IDLE_IN_TX, {"d": poc.ALLOWED_DATABASE}).scalar() == 0
    assert not poc.live_workers()
