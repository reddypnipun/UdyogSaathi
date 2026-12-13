"""Batch 5.3c.2: workspace-specific business identity (agent/business_identity.py) and its consumer in
agent/tools/action_tools.py. DATABASE-FREE: FakeLLM, in-memory stores, no provider, no network. OWNER: Tarang.

The process-wide UNIT_NAME is set to a SENTINEL for every test here: wherever a workspace identity is required, the
sentinel must never appear. The scenario builders at the top are also used by api/tests/test_workspace_agent_pg.py
(the same FakeLLM tool sequences against real PostgreSQL workspaces).

A store with a `schema` attribute stands for a workspace store in some tests here (a plain attribute on an
InMemoryStore): business_identity only reads that attribute. The real SqlStore.for_workspace attribute is checked
without a connection in test_store_workspace_reads_the_real_store_attribute, and end to end in the PostgreSQL suite."""
from __future__ import annotations

import asyncio
import contextvars
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

from agent import business_identity as bi
from agent.llm import FakeLLM
from agent.loop import run_agent
from agent.registry import build_registry
from agent.tools import action_tools
from shared.models import AgentEvent, Enquiry, EventKind, Party, PartyType, StepType

SENTINEL_UNIT = "Global Sentinel Fabricators"  # process-wide UNIT_NAME: must never appear in workspace output
NAMES = {"A": "Alpha Fabricators", "B": "Beta Engineering Works"}
WS = {"A": "ws_" + "a" * 16, "B": "ws_" + "b" * 16}  # workspace keys (schema-name shaped)
DATA = {"A": dict(buyer="Asha Auto Parts", supplier="Alpha Ispat", qty=100, phone="91000003"),
        "B": dict(buyer="Bharat Gears", supplier="Beta Ispat", qty=250, phone="91000004")}
T0 = datetime(2026, 12, 4, 9, 0)  # the enquiry's date
EVENT_AT = datetime(2026, 12, 5, 10, 0)  # the run's event date: seed rates s_sharma / s_far / s_jindal are valid then

# The pre-5.3c.2 texts of action_tools.unit_name(), copied here so a change to them fails this file.
OLD_MISSING = ("UNIT_NAME (the business name written in messages to buyers and suppliers) is not configured; "
               "ask the owner to set it in the server configuration")
OLD_INVALID = ("UNIT_NAME is not a usable business name (one line, at most 80 characters, no control characters); "
               "ask the owner to fix the server configuration")


# ================================================================ scenario builders (shared with the PostgreSQL suite)
def workspace_parties(w: str) -> list[Party]:
    """Same ids in every workspace (p_buyer, p_sup), different names and numbers."""
    d = DATA[w]
    return [Party(id="p_buyer", name=d["buyer"], type=PartyType.buyer, phone=d["phone"] + "21"),
            Party(id="p_sup", name=d["supplier"], type=PartyType.supplier, phone=d["phone"] + "05")]


def workspace_enquiry(w: str) -> Enquiry:
    return Enquiry(id="enq_1", buyer_id="p_buyer", product="steel bracket", qty=DATA[w]["qty"], place="Ludhiana",
                   freight_payer="buyer", created_at=T0)


def quote_event(w: str) -> AgentEvent:
    return AgentEvent(id=f"ev_quote_{w}", kind=EventKind.enquiry_created, enquiry_id="enq_1", created_at=EVENT_AT)


def rates_event(w: str) -> AgentEvent:
    return AgentEvent(id=f"ev_rates_{w}", kind=EventKind.enquiry_created, enquiry_id="enq_1", created_at=EVENT_AT)


def quote_script() -> list:
    """cost_enquiry -> notify_owner (G13: the owner hears first) -> draft_quote. The model's price is replaced by the
    engine's suggested price (G14); the run then waits for approval (nothing is sent)."""
    return [{"tool": "cost_enquiry", "input": {"enquiry_id": "enq_1"}},
            {"tool": "notify_owner", "input": {"text": "Costing is ready; drafting the quote for your approval."}},
            {"tool": "draft_quote", "input": {"enquiry_id": "enq_1", "price_per_piece": "500"}}]


def rates_script() -> list:
    return [{"tool": "request_rates", "input": {"party_ids": ["p_sup", "s_sharma"], "material": "MS angle",
                                                "qty_hint": "2 tonne"}}]


class MeetLLM(FakeLLM):
    """FakeLLM that, before answering its `at`-th chat call, waits at a shared barrier (bounded): two runs are then
    provably inside run_agent, each with its identity bound, at the same time."""

    def __init__(self, script, barrier: threading.Barrier, at: int = 1, timeout: float = 30.0):
        super().__init__(script)
        self.barrier, self.at, self.timeout, self.n = barrier, at, timeout, 0

    def chat(self, system, messages, tools):
        self.n += 1
        if self.n == self.at:
            self.barrier.wait(self.timeout)  # BrokenBarrierError on timeout: the test fails, it never hangs
        return super().chat(system, messages, tools)


def memory_workspace(w: str, *, workspace: bool = True):
    """A seeded in-memory store with workspace w's parties and enquiry; `workspace` gives it the schema attribute a
    workspace store has."""
    from api.deps import _seeded_store
    s = _seeded_store()
    for p in workspace_parties(w):
        s.parties[p.id] = p
    s.add_enquiry(workspace_enquiry(w))
    if workspace:
        s.schema = WS[w]
    return s


_DEFAULT = object()


def identity(w: str, name=_DEFAULT) -> bi.BusinessIdentity:
    return bi.BusinessIdentity(workspace=WS[w], unit_name=NAMES[w] if name is _DEFAULT else name)


def produced_text(store, run_id=None) -> str:
    """Everything the run(s) wrote that a person or a model reads: previews, owner messages, step summaries and
    payloads, final texts."""
    parts = [a.preview_text for a in store.list_approvals()] + list(store.owner_messages(1000))
    for r in store.list_runs():
        if run_id is None or r.id == run_id:
            parts.append(r.final_text or "")
            parts += [f"{st.summary} {st.payload}" for st in store.steps_for(r.id)]
    return "\n".join(parts)


def run_quote(store, w, llm=None):
    return run_agent(quote_event(w), store, llm or FakeLLM(quote_script()), build_registry())


def run_rates(store, w, llm=None):
    return run_agent(rates_event(w), store, llm or FakeLLM(rates_script()), build_registry())


def tool_result(store, run, name):
    (st,) = [s for s in store.steps_for(run.id) if s.type == StepType.tool_result and s.name == name]
    return st.payload


# ================================================================ fixtures
@pytest.fixture(autouse=True)
def sentinel_env(monkeypatch):
    monkeypatch.setenv("UNIT_NAME", SENTINEL_UNIT)
    monkeypatch.setenv("OWNER_PHONE", "910000009999")
    monkeypatch.delenv(bi.MODE_ENV, raising=False)
    assert bi.current_identity() is None
    yield
    assert bi.current_identity() is None  # nothing is left bound by any test


# ================================================================ local behaviour (unchanged)
def test_local_environment_behaviour_is_unchanged(monkeypatch):
    monkeypatch.setenv("UNIT_NAME", "  Patil Engineering Works ")
    assert action_tools.unit_name() == ("Patil Engineering Works", None) == bi.current_unit_name()
    for store in (None, memory_workspace("A", workspace=False)):  # a local store changes nothing
        assert action_tools.unit_name(store) == ("Patil Engineering Works", None)
    monkeypatch.setenv(bi.MODE_ENV, "local")  # exactly "local" is local too
    assert action_tools.unit_name() == ("Patil Engineering Works", None)


@pytest.mark.parametrize("value", [None, "", "   "])
def test_missing_local_configuration_keeps_its_text(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("UNIT_NAME")
    else:
        monkeypatch.setenv("UNIT_NAME", value)
    assert action_tools.unit_name() == (None, OLD_MISSING)


@pytest.mark.parametrize("value", ["x" * 81, "Patil\nWorks", "Patil Works", "Patil\x07Works"])
def test_invalid_local_configuration_keeps_its_text(monkeypatch, value):
    monkeypatch.setenv("UNIT_NAME", value)
    assert action_tools.unit_name() == (None, OLD_INVALID)
    assert action_tools.UNIT_NAME_MAX == bi.UNIT_NAME_MAX == 80


def test_local_mode_is_the_same_strict_rule_as_the_api():
    import api.workspace_context as wc
    for raw in (None, "local", "hosted", "", " ", " local", "LOCAL", "Local", "hosted ", "x"):
        env = {} if raw is None else {bi.MODE_ENV: raw}
        try:
            api_local = wc.execution_mode(env) is wc.ExecutionMode.LOCAL
        except wc.InvalidExecutionMode:
            api_local = False
        assert bi.local_mode(env) is api_local, raw
    assert bi.MODE_ENV == wc.MODE_ENV


# ================================================================ bound identity
def test_a_bound_identity_is_authoritative_and_the_environment_is_ignored(monkeypatch):
    s = memory_workspace("A")
    with bi.bind_business_identity(identity("A")):
        assert action_tools.unit_name(s) == (NAMES["A"], None)
        assert action_tools.unit_name() == (NAMES["A"], None)  # no store given: still the bound one
        monkeypatch.delenv("UNIT_NAME")
        assert action_tools.unit_name(s) == (NAMES["A"], None)
        monkeypatch.setenv(bi.MODE_ENV, "hosted")
        assert action_tools.unit_name(s) == (NAMES["A"], None)
    with bi.bind_business_identity(identity("A", "  Alpha Fabricators  ")):
        assert action_tools.unit_name(s) == (NAMES["A"], None)  # the same normalisation as UNIT_NAME


@pytest.mark.parametrize("name,problem", [(None, bi.WORKSPACE_MISSING), ("", bi.WORKSPACE_MISSING),
                                          ("   ", bi.WORKSPACE_MISSING), ("x" * 81, bi.WORKSPACE_INVALID),
                                          ("Alpha\nFab", bi.WORKSPACE_INVALID), ("Alpha\x00", bi.WORKSPACE_INVALID)])
def test_a_missing_blank_or_invalid_bound_identity_fails_closed(name, problem):
    s = memory_workspace("A")
    with bi.bind_business_identity(identity("A", name)):  # the sentinel UNIT_NAME is valid and set: never used
        assert action_tools.unit_name(s) == (None, problem)
        assert action_tools.unit_name() == (None, problem)
        run = run_rates(s, "A")
    assert "UNIT_NAME" not in problem and "server configuration" not in problem
    assert tool_result(s, run, "request_rates")["error"] == problem
    assert s.list_approvals() == [] and SENTINEL_UNIT not in produced_text(s)


def test_an_identity_for_another_workspace_is_refused():
    with bi.bind_business_identity(identity("A")):
        assert action_tools.unit_name(memory_workspace("B")) == (None, bi.MISMATCH)
    for bad_key in ("", " ws_x", None):
        with bi.bind_business_identity(bi.BusinessIdentity(workspace=bad_key, unit_name=NAMES["A"])):
            assert action_tools.unit_name() == (None, bi.MISMATCH)


def test_an_unbound_workspace_store_or_non_local_process_never_uses_the_environment(monkeypatch):
    assert action_tools.unit_name(memory_workspace("A")) == (None, bi.UNBOUND_WORKSPACE)
    local_store = memory_workspace("A", workspace=False)
    for mode in ("hosted", "", "HOSTED", "typo"):
        monkeypatch.setenv(bi.MODE_ENV, mode)
        assert action_tools.unit_name(local_store) == (None, bi.UNBOUND_NOT_LOCAL)
        assert action_tools.unit_name() == (None, bi.UNBOUND_NOT_LOCAL)


def test_store_workspace_reads_the_real_store_attribute():
    """The duck-typed attribute, on the real classes (no connection is made: engines connect lazily)."""
    import api.workspace_storage as wsg
    from api.store_sql import SqlStore, WorkspaceSchema
    from api.tests.test_workspace_storage import PG_PLACEHOLDER
    engine = wsg.make_runtime_engine(PG_PLACEHOLDER)
    try:
        assert bi.store_workspace(SqlStore.for_workspace(engine, WorkspaceSchema(WS["A"]))) == WS["A"]
    finally:
        engine.dispose()
    legacy = SqlStore("sqlite://")
    try:
        assert bi.store_workspace(legacy) is None
    finally:
        legacy.close()
    assert bi.store_workspace(memory_workspace("A", workspace=False)) is None and bi.store_workspace(None) is None


# ================================================================ nesting and restoration
def test_nested_bindings_restore_the_previous_identity():
    with bi.bind_business_identity(identity("A")) as outer:
        assert bi.current_identity() is outer
        with bi.bind_business_identity(identity("A", "Alpha Fab Unit 2")):  # same workspace: allowed
            assert action_tools.unit_name() == ("Alpha Fab Unit 2", None)
        assert action_tools.unit_name() == (NAMES["A"], None)
        with pytest.raises(bi.BusinessIdentityConflict):
            with bi.bind_business_identity(identity("B")):
                pass
        assert bi.current_identity() is outer
        with bi.bind_business_identity(identity("B"), allow_switch=True):  # trusted internal code only
            assert action_tools.unit_name(memory_workspace("B")) == (NAMES["B"], None)
        assert action_tools.unit_name(memory_workspace("A")) == (NAMES["A"], None)
    assert bi.current_identity() is None


def test_restoration_is_exception_safe():
    with pytest.raises(ZeroDivisionError):
        with bi.bind_business_identity(identity("A")):
            1 / 0
    assert bi.current_identity() is None
    with bi.bind_business_identity(identity("A")) as outer:
        with pytest.raises(KeyError):
            with bi.bind_business_identity(identity("A", "Inner")):
                raise KeyError("x")
        assert bi.current_identity() is outer
    with pytest.raises(TypeError):
        with bi.bind_business_identity({"workspace": WS["A"], "unit_name": NAMES["A"]}):  # only the trusted type
            pass
    assert bi.current_identity() is None


@pytest.mark.parametrize("bad", [None, identity("A", ""), identity("A", "   "), identity("A", "x" * 81),
                                 bi.BusinessIdentity(workspace="", unit_name=NAMES["A"]), {"unit_name": "x"}])
def test_run_with_business_identity_refuses_to_start_without_a_usable_identity(bad):
    called = []
    with pytest.raises(bi.BusinessIdentityUnavailable):
        bi.run_with_business_identity(bad, lambda: called.append(1))
    assert called == [] and bi.current_identity() is None


def test_run_with_business_identity_binds_only_for_the_call():
    assert bi.run_with_business_identity(identity("B"), lambda x: (x, action_tools.unit_name()), 7) == (
        7, (NAMES["B"], None))
    with pytest.raises(RuntimeError):
        bi.run_with_business_identity(identity("B"), lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert bi.current_identity() is None


# ================================================================ the real consumer: production run_agent + tools
@pytest.mark.parametrize("w", ["A", "B"])
def test_draft_quote_and_request_rates_write_the_bound_workspace_name(w):
    other = "B" if w == "A" else "A"
    s = memory_workspace(w)
    run_q = bi.run_with_business_identity(identity(w), run_quote, s, w)
    run_r = bi.run_with_business_identity(identity(w), run_rates, s, w)
    assert run_q.status == run_r.status == "waiting_approval"
    quote = [a for a in s.list_approvals() if a.action == "send_quote"]
    rates = [a for a in s.list_approvals() if a.action == "request_rates"]
    assert len(quote) == 1 and len(rates) == 2
    assert f"Quotation from {NAMES[w]}" in quote[0].preview_text and DATA[w]["buyer"] in quote[0].preview_text
    assert all(a.preview_text.endswith(f"Dhanyavaad, {NAMES[w]}.") for a in rates)
    assert any(DATA[w]["supplier"] in a.preview_text for a in rates)
    out = produced_text(s)
    assert NAMES[other] not in out and DATA[other]["buyer"] not in out and SENTINEL_UNIT not in out
    for a in quote + rates:  # nothing is approved or sent
        assert a.status.value == "pending"


def test_an_unbound_workspace_run_drafts_nothing_and_never_uses_the_environment(monkeypatch):
    s = memory_workspace("A")
    run = run_quote(s, "A")
    assert tool_result(s, run, "draft_quote")["error"] == bi.UNBOUND_WORKSPACE
    monkeypatch.setenv(bi.MODE_ENV, "hosted")
    local_store = memory_workspace("A", workspace=False)
    run2 = run_rates(local_store, "A")
    assert tool_result(local_store, run2, "request_rates")["error"] == bi.UNBOUND_NOT_LOCAL
    for st in (s, local_store):
        assert st.list_approvals() == [] and SENTINEL_UNIT not in produced_text(st)


def test_decision_time_verification_uses_the_bound_identity_too():
    """check_rates_approval / check_quote_approval (called by api.approvals.decide before any send) render the
    expected text with unit_name(store): it must be the bound workspace name, never UNIT_NAME."""
    s = memory_workspace("A")
    bi.run_with_business_identity(identity("A"), run_rates, s, "A")
    bi.run_with_business_identity(identity("A"), run_quote, s, "A")
    rate_appr = next(a for a in s.list_approvals() if a.action == "request_rates")
    quote_appr = next(a for a in s.list_approvals() if a.action == "send_quote")
    with bi.bind_business_identity(identity("A")):
        assert action_tools.check_rates_approval(s, rate_appr) is None
        assert action_tools.check_quote_approval(s, quote_appr) is None
    with bi.bind_business_identity(identity("A", "Renamed Fabricators")):  # the preview no longer matches
        assert action_tools.check_rates_approval(s, rate_appr).guardrail == "G7"
        assert action_tools.check_quote_approval(s, quote_appr).guardrail == "G7"
    block = action_tools.check_rates_approval(s, rate_appr)  # unbound: refused, never the sentinel UNIT_NAME
    assert block.guardrail == "G7" and bi.UNBOUND_WORKSPACE in block.reason
    assert action_tools.check_quote_approval(s, quote_appr).guardrail == "G7"


# ================================================================ workers, threads, tasks
def test_one_worker_runs_different_businesses_in_sequence_without_carry_over():
    stores = {w: memory_workspace(w) for w in "AB"}
    order = ["A", "B", "A", "B"]
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="bi-seq") as ex:  # ONE thread for every job
        worker = ex.submit(threading.get_ident).result(10)
        for w in order:
            assert ex.submit(bi.current_identity).result(10) is None  # nothing left from the previous job
            fut = ex.submit(lambda w=w: (threading.get_ident(),
                                         bi.run_with_business_identity(identity(w), run_rates, stores[w], w)))
            tid, run = fut.result(30)
            assert tid == worker and run.status == "waiting_approval"
        assert ex.submit(bi.current_identity).result(10) is None
    for w in "AB":
        texts = [a.preview_text for a in stores[w].list_approvals()]
        assert len(texts) == 4 and all(t.endswith(f"Dhanyavaad, {NAMES[w]}.") for t in texts)
        assert NAMES["B" if w == "A" else "A"] not in produced_text(stores[w])


def test_concurrent_threads_each_see_only_their_own_identity():
    stores = {w: memory_workspace(w) for w in "AB"}
    barrier = threading.Barrier(2)
    seen = {}

    def job(w):
        llm = MeetLLM(quote_script(), barrier, at=3)  # both runs wait just before draft_quote: provably overlapping
        run = bi.run_with_business_identity(identity(w), run_quote, stores[w], w, llm)
        seen[w] = bi.current_identity()
        return run

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="bi-par") as ex:
        runs = {w: ex.submit(job, w) for w in "AB"}
        done = {w: f.result(60) for w, f in runs.items()}
    assert all(r.status == "waiting_approval" for r in done.values()) and seen == {"A": None, "B": None}
    for w in "AB":
        (q,) = [a for a in stores[w].list_approvals() if a.action == "send_quote"]
        assert f"Quotation from {NAMES[w]}" in q.preview_text
        out = produced_text(stores[w])
        assert NAMES["B" if w == "A" else "A"] not in out and SENTINEL_UNIT not in out


def test_concurrent_async_tasks_each_see_only_their_own_identity():
    stores = {w: memory_workspace(w) for w in "AB"}

    async def task(w, barrier):
        with bi.bind_business_identity(identity(w)):
            await asyncio.wait_for(barrier.wait(), 10)  # both tasks are inside their bindings now
            first = action_tools.unit_name(stores[w])
            await asyncio.sleep(0)
            return first, action_tools.unit_name(stores[w]), run_rates(stores[w], w).status

    async def main():
        barrier = asyncio.Barrier(2)
        return await asyncio.gather(task("A", barrier), task("B", barrier))

    got = asyncio.run(main())
    assert got == [((NAMES["A"], None), (NAMES["A"], None), "waiting_approval"),
                   ((NAMES["B"], None), (NAMES["B"], None), "waiting_approval")]
    for w in "AB":
        assert all(a.preview_text.endswith(f"Dhanyavaad, {NAMES[w]}.") for a in stores[w].list_approvals())


def test_explicit_propagation_to_a_worker_and_refusal_after_the_binding_ends(monkeypatch):
    ws_store, local_store = memory_workspace("A"), memory_workspace("A", workspace=False)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="bi-prop") as ex:
        with bi.bind_business_identity(identity("A")):
            ctx = contextvars.copy_context()
            assert ex.submit(ctx.run, action_tools.unit_name, ws_store).result(10) == (NAMES["A"], None)
            # a plain submit does not carry the binding: a workspace store refuses; a local store in local mode is
            # ordinary local execution (UNIT_NAME), exactly as before this batch
            assert ex.submit(action_tools.unit_name, ws_store).result(10) == (None, bi.UNBOUND_WORKSPACE)
            assert ex.submit(action_tools.unit_name, local_store).result(10) == (SENTINEL_UNIT, None)
            monkeypatch.setenv(bi.MODE_ENV, "hosted")
            assert ex.submit(action_tools.unit_name, local_store).result(10) == (None, bi.UNBOUND_NOT_LOCAL)
            monkeypatch.delenv(bi.MODE_ENV)
        # the binding's block has ended: the copied context still holds it, closed, and refuses
        assert ctx.run(action_tools.unit_name, ws_store) == (None, bi.ENDED)
        assert ex.submit(ctx.run, action_tools.unit_name, local_store).result(10) == (None, bi.ENDED)
        assert ex.submit(ctx.run, run_rates, ws_store, "A").result(30).status != "waiting_approval"
    assert ws_store.list_approvals() == []


def test_a_task_that_outlives_its_binding_is_refused():
    s = memory_workspace("A")

    async def main():
        gate = asyncio.Event()

        async def late():
            await gate.wait()
            return action_tools.unit_name(s)
        with bi.bind_business_identity(identity("A")):
            t = asyncio.create_task(late())  # copies the context, binding included
            await asyncio.sleep(0)
        gate.set()
        return await asyncio.wait_for(t, 10)
    assert asyncio.run(main()) == (None, bi.ENDED)


def test_runs_never_modify_the_process_environment():
    before = dict(os.environ)
    stores = {w: memory_workspace(w) for w in "AB"}
    with ThreadPoolExecutor(max_workers=2) as ex:
        futs = [ex.submit(bi.run_with_business_identity, identity(w), run_quote, stores[w], w) for w in "AB"]
        for f in futs:
            f.result(60)
    with bi.bind_business_identity(identity("A", None)):
        run_rates(stores["A"], "A")
    assert dict(os.environ) == before and os.environ["UNIT_NAME"] == SENTINEL_UNIT
