"""Batch 5.8: durable hosted agent execution, fencing and quota accounting. OFFLINE. OWNER: Tarang.

System under test (production code): api.hosted_execution (ExecutionPolicy, JobRepository, HostedExecution,
FencedStore, MeteredLLM) on a real control plane (SQLite) and a schema-mapped workspace store, running the REAL agent
(agent.loop.run_agent, the real registry) with FakeLLM only. No provider is ever called. PostgreSQL row locks, SKIP
LOCKED, advisory locks and PgBouncer: api/tests/test_hosted_pg.py.
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

import api.control_plane as cp
import api.workspace_context as wc
from agent.llm import FakeLLM
from api import hosted_execution as hx
from api.store_sql import metadata
from api.tests.hosted_fixtures import Desk, OWNER_ID, WS_A


def policy(**kw) -> hx.ExecutionPolicy:
    base = dict(provider_budget_units=40, workspace_budget_units=12, trial_budget_units=4, units_per_job=3,
                max_concurrent=2, max_concurrent_per_workspace=1, max_queued_per_workspace=3, lease_seconds=30)
    return hx.ExecutionPolicy(**{**base, **kw})


class Stores:
    """The resolver seam: hands out the desk's workspace store (production: SqlStoreResolver)."""

    def __init__(self, store):
        self.store, self.calls = store, 0

    def store_for(self, record):
        self.calls += 1
        assert record.schema == WS_A
        return self.store


@pytest.fixture
def env(tmp_path):
    d = Desk(tmp_path)
    d.repo = hx.JobRepository(d.control, policy(), clock=d.clock)
    d.llms = []

    def llm_factory(script=None):
        llm = FakeLLM(list(d.script))
        d.llms.append(llm)
        return llm

    d.script = [{"text": "Noted."}]
    d.exe = hx.HostedExecution(d.repo, directory=cp.ControlPlaneDirectory(d.cp), stores=Stores(d.store),
                               llm_factory=llm_factory, clock=d.clock, poll_seconds=0.05)
    yield d
    d.exe.shutdown(5)
    d.close()


def admit(d, key="key-000001", text="What is today's MS angle rate?", kind="business"):
    return d.repo.admit(workspace_id="wsA", workspace_kind=kind, user_id=OWNER_ID, idempotency_key=key, text_=text)


def job_row(d, job_id):
    with d.control.connect() as c:
        return c.execute(select(cp.agent_jobs).where(cp.agent_jobs.c.job_id == job_id)).one()


def budget(d, scope="wsA"):
    return d.repo.budget(scope, hx._period(d.clock()))


def runs(d):
    with d.store._read() as c:  # noqa: SLF001
        return c.execute(select(func.count()).select_from(metadata.tables["agent_runs"])).scalar_one()


# ================================================================ policy (no invented production values)
def test_policy_is_disabled_by_default_and_every_budget_must_be_explicit():
    assert hx.ExecutionPolicy.from_env({}) is None
    with pytest.raises(hx.ExecutionUnavailable):
        hx.ExecutionPolicy.from_env({"AGENT_EXECUTION_ENABLED": "1"})
    env = {"AGENT_EXECUTION_ENABLED": "1", "AGENT_PROVIDER_BUDGET_UNITS": "1000", "AGENT_WORKSPACE_BUDGET_UNITS": "50",
           "AGENT_TRIAL_BUDGET_UNITS": "10", "AGENT_UNITS_PER_JOB": "8", "AGENT_MAX_CONCURRENT": "4",
           "AGENT_MAX_CONCURRENT_PER_WORKSPACE": "1", "AGENT_MAX_QUEUED_PER_WORKSPACE": "5"}
    p = hx.ExecutionPolicy.from_env(env)
    assert p.reserve_percent == 25 and p.global_limit == 750  # the provider budget minus the 25% reserve
    assert hx.ExecutionPolicy.from_env({**env, "AGENT_PROVIDER_RESERVE_PERCENT": "40"}).global_limit == 600
    for bad in ({"AGENT_UNITS_PER_JOB": "0"}, {"AGENT_PROVIDER_RESERVE_PERCENT": "95"}, {"AGENT_MAX_CONCURRENT": "x"},
                {"AGENT_MAX_CONCURRENT_PER_WORKSPACE": "5", "AGENT_MAX_CONCURRENT": "4"}):
        with pytest.raises(hx.ExecutionUnavailable):
            hx.ExecutionPolicy.from_env({**env, **bad})


# ================================================================ admission, idempotency, quota
def test_admission_is_idempotent_and_reserves_quota_exactly_once(env):
    d = env
    job, created = admit(d)
    again, created2 = admit(d)
    assert created and not created2 and again["job_id"] == job["job_id"] and job["state"] == "queued"
    assert budget(d) == {"limit": 12, "reserved": 3, "used": 0}
    assert budget(d, cp.GLOBAL_QUOTA_SCOPE) == {"limit": 30, "reserved": 3, "used": 0}  # 40 - 25% reserve
    with pytest.raises(hx.IdempotencyConflict):
        admit(d, text="a different request under the same key")
    for bad in ({"key": "short"}, {"text": ""}, {"text": "x" * (hx.TEXT_MAX + 1)}):
        with pytest.raises(hx.InvalidJob):
            admit(d, **{"key": "key-000002", **bad})


def test_the_queue_and_both_budgets_are_hard_limits(env):
    d = env
    for i in range(3):
        admit(d, key=f"key-00000{i}")
    with pytest.raises(hx.QueueFull):  # 3 open jobs per workspace
        admit(d, key="key-000009")
    assert budget(d)["reserved"] == 9
    d.repo.policy = policy(max_queued_per_workspace=10)
    admit(d, key="key-000010")  # 12 of 12 units
    with pytest.raises(hx.QuotaExhausted):
        admit(d, key="key-000011")
    assert budget(d) == {"limit": 12, "reserved": 12, "used": 0}
    d.repo.policy = policy(max_queued_per_workspace=10, workspace_budget_units=100, provider_budget_units=16)
    with pytest.raises(hx.QuotaExhausted):  # the global limit (16 - 25% = 12) is reached too
        admit(d, key="key-000012")


def test_concurrent_admissions_never_exceed_the_limit(env):
    d = env
    d.repo.policy = policy(max_queued_per_workspace=50, workspace_budget_units=10)
    out = []

    def go(i):
        try:
            admit(d, key=f"key-race-{i:03d}")
            out.append("ok")
        except hx.QuotaExhausted:
            out.append("quota")

    threads = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert out.count("ok") == 3 and budget(d)["reserved"] == 9  # floor(10 / 3) jobs, never more


def test_cancel_and_get_are_scoped_and_get_never_changes_anything(env):
    d = env
    job, _ = admit(d)
    before = job_row(d, job["job_id"])
    for _ in range(3):
        assert d.repo.get("wsA", job["job_id"])["state"] == "queued"
    assert job_row(d, job["job_id"]) == before  # a read executes, claims and settles nothing
    with pytest.raises(hx.JobNotFound):
        d.repo.get("wsB", job["job_id"])  # another workspace never sees it
    with pytest.raises(hx.JobNotFound):
        d.repo.cancel("wsB", job["job_id"])
    assert d.repo.cancel("wsA", job["job_id"])["state"] == "cancelled"
    assert budget(d) == {"limit": 12, "reserved": 0, "used": 0}  # the reservation is released
    assert d.repo.cancel("wsA", job["job_id"])["state"] == "cancelled"  # idempotent
    assert d.exe.run_once() is None  # nothing to claim


# ================================================================ execution
def test_a_job_runs_the_real_agent_with_the_workspace_identity_and_settles(env):
    d = env
    job, _ = admit(d)
    assert d.exe.run_once() == "succeeded"
    row = job_row(d, job["job_id"])
    assert row.state == "succeeded" and row.quota_reserved == 0 and row.quota_used == 1 and row.effects_started
    assert row.result_run_id and runs(d) == 1 and row.lease_owner is None
    assert budget(d) == {"limit": 12, "reserved": 0, "used": 1}
    run = next(r for r in d.store.list_runs() if r.id == row.result_run_id)
    assert run.status in ("done", "waiting_approval") and run.final_text


def test_imported_voice_transcript_keeps_sender_and_spoken_channel(env):
    d = env
    party = d.add_party()
    job, created = d.repo.admit(workspace_id="wsA", workspace_kind="business", user_id=OWNER_ID,
                                idempotency_key="voice-import-001", text_="MS angle 12 mm, ninety rupees",
                                party_id=party.id, channel="manual_voice")
    assert created and job["kind"] == "inbound_message"
    assert d.exe.run_once() == "succeeded"
    with d.store._read() as conn:
        raw = conn.execute(select(metadata.tables["raw_inputs"])).one()
    assert raw.party_id == party.id and raw.channel == "manual_voice"
    assert raw.text == "MS angle 12 mm, ninety rupees"
    assert budget(d)["used"] == 1


def test_trial_import_keeps_fictional_sender_and_uses_trial_budget(tmp_path):
    d = Desk(tmp_path, kind="trial")
    try:
        party = d.add_party()
        d.repo = hx.JobRepository(d.control, policy(), clock=d.clock)
        job, created = d.repo.admit(workspace_id="wsA", workspace_kind="trial", user_id=OWNER_ID,
                                    idempotency_key="trial-import-01", text_="MS angle 12 mm",
                                    party_id=party.id, channel="manual_text")
        worker = hx.HostedExecution(d.repo, directory=cp.ControlPlaneDirectory(d.cp), stores=Stores(d.store),
                                    llm_factory=lambda: FakeLLM([{"text": "Noted."}]), clock=d.clock)
        assert created and job["kind"] == "inbound_message"
        assert worker.run_once() == "succeeded"
        assert d.repo.budget("wsA", hx._period(d.clock())) == {"limit": 4, "reserved": 0, "used": 1}
    finally:
        d.close()


def test_a_workspace_without_a_business_name_fails_closed_before_any_effect(tmp_path):
    d = Desk(tmp_path, unit_name=None)
    try:
        repo = hx.JobRepository(d.control, policy(), clock=d.clock)
        exe = hx.HostedExecution(repo, directory=cp.ControlPlaneDirectory(d.cp), stores=Stores(d.store),
                                 llm_factory=lambda: FakeLLM([{"text": "x"}]), clock=d.clock)
        job, _ = repo.admit(workspace_id="wsA", workspace_kind="business", user_id=OWNER_ID,
                            idempotency_key="key-000001", text_="hi")
        assert exe.run_once() == "failed"
        row = job_row(d, job["job_id"])
        assert row.error == "business_identity" and not row.effects_started and row.quota_used == 0
    finally:
        d.close()


class Hook(FakeLLM):
    """A FakeLLM that runs `on_chat` before answering (simulates a concurrent event during the LLM call)."""

    def __init__(self, script, on_chat):
        super().__init__(script)
        self.on_chat = on_chat

    def chat(self, *a, **kw):
        self.on_chat()
        return super().chat(*a, **kw)


def _hooked(d, on_chat, script=None):
    d.exe._llm_factory = lambda: Hook(script or [{"text": "Noted."}], on_chat)  # noqa: SLF001


def test_cancelling_a_running_job_fences_off_every_further_write(env):
    d = env
    job, _ = admit(d)
    _hooked(d, lambda: d.repo.cancel("wsA", job["job_id"]))
    assert d.exe.run_once() == "cancelled"
    row = job_row(d, job["job_id"])
    assert row.state == "cancelled" and row.quota_reserved == 0 and row.quota_used == 1
    run = d.store.list_runs()[0]
    assert run.status == "running"  # its final write was refused by the fence: nothing after the cancellation


@pytest.mark.parametrize("revoke", ["suspend_workspace", "remove_membership", "disable_account"])
def test_revoked_authority_stops_the_worker_from_writing(env, revoke):
    d = env
    job, _ = admit(d)
    action = {"suspend_workspace": lambda: d.adm.suspend_workspace("wsA"),
              "remove_membership": lambda: d.adm.remove_membership("asha", "wsA"),
              "disable_account": lambda: d.adm.set_status("asha", "disabled")}[revoke]
    _hooked(d, action)
    assert d.exe.run_once() == "failed"
    row = job_row(d, job["job_id"])
    assert row.error == "authority_revoked" and d.store.list_runs()[0].status == "running"


def test_a_stale_worker_cannot_commit_after_its_lease_was_taken_over(env):
    d = env
    d.repo.policy = policy(max_attempts=3)
    job, _ = admit(d)
    other = hx.JobRepository(d.control, d.repo.policy, clock=d.clock)
    taken = {}

    def expire_and_take_over():
        d.clock.advance(seconds=31)  # the lease (30 s) expired while the LLM call was in flight
        taken["claim"] = other.claim("worker-2")

    _hooked(d, expire_and_take_over)
    assert d.exe.run_once() == "lost"  # its next write was fenced off; it settles nothing
    row = job_row(d, job["job_id"])
    # the takeover found effects already started (the run record): never replayed -> interrupted, charged in full
    assert taken["claim"] is None and row.state == "interrupted" and row.quota_reserved == 0 and row.quota_used == 3
    assert d.store.list_runs()[0].status == "running" and runs(d) == 1
    assert budget(d) == {"limit": 12, "reserved": 0, "used": 3}


def test_recovery_requeues_only_attempts_that_wrote_nothing(env):
    d = env
    job, _ = admit(d)
    claim = d.repo.claim("worker-1")
    assert claim.token == 1 and claim.attempt == 1
    d.clock.advance(seconds=31)  # the worker died before any write
    again = d.repo.claim("worker-2")  # recovery + a new claim in one transaction
    assert again.job_id == job["job_id"] and again.token == 2 and again.attempt == 2
    assert budget(d) == {"limit": 12, "reserved": 3, "used": 3}  # the dead attempt charged in full, a new reservation
    assert d.repo.finish(claim, state="succeeded", units=0) is False  # the stale attempt settles nothing
    with pytest.raises(hx.FenceRefused) as e:
        d.repo.mark_effects(claim)
    assert e.value.reason == "lease"
    d.clock.advance(seconds=31)
    assert d.repo.claim("worker-3") is None  # attempts exhausted (2): failed, never retried again
    row = job_row(d, job["job_id"])
    assert row.state == "failed" and row.error.startswith("attempts_exhausted") and row.quota_reserved == 0


def test_claims_respect_global_and_per_workspace_concurrency(env):
    d = env
    d.repo.policy = policy(max_queued_per_workspace=5)
    a, _ = admit(d, key="key-000001")
    b, _ = admit(d, key="key-000002")
    first = d.repo.claim("w1")
    assert first.job_id == a["job_id"]
    assert d.repo.claim("w2") is None  # one running job per workspace
    assert d.repo.finish(first, state="succeeded", units=1)
    assert d.repo.claim("w2").job_id == b["job_id"]


def test_the_meter_caps_llm_calls_at_the_reservation(env):
    d = env
    d.repo.policy = policy(units_per_job=1)
    job, _ = admit(d)
    d.script = [{"tool": "list_parties", "input": {}}, {"text": "never reached"}]
    assert d.exe.run_once() == "failed"
    row = job_row(d, job["job_id"])
    assert row.error == "unit_cap" and row.quota_used == 1 and budget(d) == {"limit": 12, "reserved": 0, "used": 1}


def test_shutdown_interrupts_a_running_attempt_instead_of_replaying_it(env):
    d = env
    job, _ = admit(d)
    _hooked(d, d.exe.request_stop, script=[{"tool": "list_parties", "input": {}}, {"text": "x"}])
    assert d.exe.run_once() == "interrupted"
    row = job_row(d, job["job_id"])
    assert row.state == "interrupted" and row.error == "interrupted:shutdown" and row.quota_reserved == 0


def test_worker_threads_are_tracked_and_shutdown_is_bounded(env):
    d = env
    job, _ = admit(d)
    d.exe.start(2)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and d.repo.get("wsA", job["job_id"])["state"] != "succeeded":
        time.sleep(0.05)
    assert d.repo.get("wsA", job["job_id"])["state"] == "succeeded" and d.exe.alive() == 2
    assert d.exe.shutdown(10) is True and d.exe.alive() == 0
    with pytest.raises(hx.ExecutionUnavailable):
        d.exe.start(1)


def test_runtime_close_stops_workers_before_the_engines_are_closed(env):
    d = env
    closed = []
    owner = SimpleNamespace(close=lambda: closed.append(d.exe.stopping))
    rt = wc.HostedRuntime(membership=SimpleNamespace(resolve=lambda r: None),
                          directory=SimpleNamespace(lookup=lambda w: None),
                          stores=SimpleNamespace(store_for=lambda r: None), owner=owner, execution=d.exe)
    assert rt.execution is d.exe
    assert rt.close(timeout=5) is True and closed == [True]  # the stop was requested before the owner closed
    assert d.exe.run_once() is None  # a stopped executor claims nothing
    d.exe._stop.clear()  # noqa: SLF001 - even if it were not stopped, the closed runtime refuses its operations
    with pytest.raises(wc.HostedModeUnavailable):
        d.exe.run_once()


# ================================================================ single-flight schema verification
def test_cold_schema_verification_is_single_flight(placeholder_engines):
    rt, _ad = placeholder_engines
    calls, gate = [], threading.Event()

    def slow_verify(engine, ws):
        calls.append(ws)
        gate.wait(2)

    res = wc.SqlStoreResolver(rt, verify=slow_verify)
    rec = wc.WorkspaceRecord("wsA", WS_A, wc.WorkspaceConfig())
    threads = [threading.Thread(target=res.store_for, args=(rec,)) for _ in range(6)]
    for t in threads:
        t.start()
    time.sleep(0.2)
    gate.set()
    for t in threads:
        t.join()
    assert len(calls) == 1 and res.verifications == 1


@pytest.fixture
def placeholder_engines():
    """Engines that are never connected (the verification seam is replaced): api.tests.test_workspace_context's."""
    import api.workspace_storage as wsg
    from api.tests.test_workspace_context import PG_PLACEHOLDER, _never_connect
    rt, ad = _never_connect(wsg.make_runtime_engine(PG_PLACEHOLDER)), _never_connect(wsg.make_admin_engine(PG_PLACEHOLDER))
    yield rt, ad
    rt.dispose()
    ad.dispose()

def test_job_ids_keep_admission_order_when_created_at_ties():
    ids = [hx.new_job_id() for _ in range(2000)]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    assert all(hx.JOB_ID_RE.fullmatch(i) for i in ids)


class BoomLLM(FakeLLM):
    """Chat always fails the way a provider outage does (after the SDK's own retries are exhausted)."""

    def chat(self, *a, **kw):
        raise RuntimeError("provider unavailable")


def test_llm_failure_finishes_the_job_failed_not_succeeded(env):
    """A run that ends in error must not report job success (outcome mapping parity with local run status)."""
    env.exe._llm_factory = lambda: BoomLLM([])  # noqa: SLF001
    job, _ = admit(env, key="key-llmfail1", text="What is today's MS angle rate?")
    assert env.exe.run_once() == "failed"
    row = job_row(env, job["job_id"])
    assert row.state == "failed" and row.error == "error" and row.result_run_id


def test_enquiry_created_job_stores_the_enquiry(env):
    """Direct enquiry creation: admit(kind=enquiry_created) stores the row in the worker, then runs the agent."""
    job, created = env.repo.admit(
        workspace_id="wsA", workspace_kind="business", user_id=OWNER_ID, idempotency_key="key-enq0001",
        text_="200 MS brackets", enquiry={"id": "enq_hosted1", "buyer_id": None, "product": "MS brackets",
                                          "qty": 200, "place": "Pune", "freight_payer": "seller",
                                          "buyer_price": "126.73"})
    assert created
    assert env.exe.run_once() == "succeeded"
    enquiry = env.store.get_enquiry("enq_hosted1")
    assert enquiry is not None and enquiry.qty == 200 and enquiry.buyer_id is None
