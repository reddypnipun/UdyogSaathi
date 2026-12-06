"""Persistent rate rejection: model invariant, atomic store decisions, costing, routes, Confirm/Wrong buttons.
OWNER: Tarang. Run: pytest -q api/tests/test_rate_decisions.py

States: awaiting (neither flag), confirmed, rejected. Only an awaiting rate can change; a repeat is idempotent, the
opposite decision is a conflict. Offline: dry run, FakeLLM, network blocked, env scoped per test.
"""
import threading
from datetime import date, datetime
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import api.deps
import api.main
from agent.store import InMemoryStore
from api import whatsapp
from shared.models import AgentEvent, Basis, Enquiry, EventKind, FreightRate, Rate

OWNER = "910000000099"  # fake demo numbers
SUPPLIER = "910000000001"  # seed: Sharma Steel
c = TestClient(api.main.app)


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("WHATSAPP_DRY_RUN", "1")
    monkeypatch.setenv("USE_FAKE_LLM", "1")
    monkeypatch.setenv("STT_PROVIDER", "fake")
    monkeypatch.setenv("OWNER_PHONE", OWNER)

    def no_network(self, request):
        raise AssertionError("real network call attempted")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    whatsapp._clear_transport_log()
    yield
    whatsapp._clear_transport_log()


@pytest.fixture
def store(monkeypatch):
    s = api.deps._seeded_store()
    monkeypatch.setattr(api.deps, "get_store", lambda: s)
    monkeypatch.setattr(api.main, "get_store", lambda: s)
    return s


@pytest.fixture
def events(monkeypatch, store):
    """Agent runs replaced by a recorder that also notes the rate's stored state at the moment the run starts."""
    got = []

    def record(ev):
        rid = ev.text.split("rate ", 1)[1].split(" ", 1)[0] if ev.text and "rate " in ev.text else None
        r = store.get_rate(rid) if rid else None
        got.append((ev, r.rejected_by_owner if r else None))

    monkeypatch.setattr(api.deps, "process_event", record)
    return got


def material(s=None, party="s_sharma", rate="91.40", quoted=date(2026, 12, 5), **kw) -> Rate:
    r = Rate(party_id=party, material="MS angle", rate_per_kg_ex_gst=Decimal(rate), gst_pct=Decimal("18"),
             basis=Basis.delivered, quoted_on=quoted, valid_until=date(2026, 12, 20), **kw)
    if s is not None:
        s.add_rate(r)
    return r


def freight(s=None, **kw) -> FreightRate:
    f = FreightRate(party_id="t_a", route_from="Mandi Gobindgarh", route_to="Ludhiana unit", trip_rate=Decimal("1650"),
                    capacity_kg=Decimal("1000"), quoted_on=date(2026, 12, 5), valid_until=date(2026, 12, 20), **kw)
    if s is not None:
        s.add_rate(f)
    return f


KINDS = [material, freight]


# ================================================================ model
@pytest.mark.parametrize("make", KINDS)
def test_new_rates_are_awaiting(make):
    r = make()
    assert (r.confirmed_by_owner, r.rejected_by_owner) == (False, False)


@pytest.mark.parametrize("make", KINDS)
def test_confirmed_and_rejected_together_is_invalid(make):
    with pytest.raises(ValidationError, match="both confirmed and rejected"):
        make(confirmed_by_owner=True, rejected_by_owner=True)
    assert make(rejected_by_owner=True).rejected_by_owner and make(confirmed_by_owner=True).confirmed_by_owner


def test_old_rate_json_without_the_new_field_still_loads():
    data = material(confirmed_by_owner=True).model_dump(mode="json")
    data.pop("rejected_by_owner", None)
    assert Rate(**data).rejected_by_owner is False
    s = api.deps._seeded_store()  # the seed file has no rejected_by_owner
    assert s.rates and not any(r.rejected_by_owner for r in s.rates + s.freight)


# ================================================================ store: get_rate, decide_rate
@pytest.mark.parametrize("make", KINDS)
def test_get_rate_finds_material_and_freight(make):
    s = InMemoryStore()
    r = make(s)
    assert s.get_rate(r.id) is r and s.get_rate("rate_missing") is None


@pytest.mark.parametrize("make", KINDS)
def test_confirm_transitions_once_then_is_idempotent_and_blocks_rejection(make):
    s = InMemoryStore()
    r = make(s)
    assert s.decide_rate(r.id, True) == "confirmed"
    assert s.decide_rate(r.id, True) == "already_confirmed"
    assert s.decide_rate(r.id, False) == "conflict"
    assert (r.confirmed_by_owner, r.rejected_by_owner) == (True, False)


@pytest.mark.parametrize("make", KINDS)
def test_reject_transitions_once_then_is_idempotent_and_blocks_confirmation(make):
    s = InMemoryStore()
    r = make(s)
    assert s.decide_rate(r.id, False) == "rejected"
    assert s.decide_rate(r.id, False) == "already_rejected"
    assert s.decide_rate(r.id, True) == "conflict"
    assert (r.confirmed_by_owner, r.rejected_by_owner) == (False, True)
    assert r in (s.rates + s.freight)  # kept for the record


def test_unknown_rate_is_not_found():
    assert InMemoryStore().decide_rate("rate_missing", True) == "not_found"


class _SlowFlags:
    """First read of confirmed_by_owner in each thread waits for the other thread, after reading the value."""
    barrier = None  # set per test (a plain class attribute, not a model field)

    def __getattribute__(self, name):
        value = super().__getattribute__(name)
        if name == "confirmed_by_owner" and _SlowFlags.barrier is not None:  # None: setup reads (add_rate's check)
            seen = object.__getattribute__(self, "__dict__").setdefault("_readers", set())
            if threading.get_ident() not in seen:
                seen.add(threading.get_ident())
                try:
                    _SlowFlags.barrier.wait()
                except threading.BrokenBarrierError:
                    pass
        return value


class _SlowRate(_SlowFlags, Rate):
    pass


class _SlowFreight(_SlowFlags, FreightRate):
    pass


@pytest.mark.parametrize("slow,make", [(_SlowRate, material), (_SlowFreight, freight)])
@pytest.mark.parametrize("decisions", [(True, False), (True, True), (False, False)])
def test_concurrent_decisions_have_exactly_one_winner(slow, make, decisions):
    s = InMemoryStore()
    r = slow.model_construct(**make().model_dump())  # an awaiting rate; no validator run, so no pause here
    _SlowFlags.barrier = None  # no pause while staging; the two deciding threads race below
    s.add_rate(r)
    _SlowFlags.barrier = threading.Barrier(2, timeout=0.5)
    out = [None, None]
    threads = [threading.Thread(target=lambda i=i, ok=ok: out.__setitem__(i, s.decide_rate(r.id, ok)))
               for i, ok in enumerate(decisions)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    winners = [o for o in out if o in ("confirmed", "rejected")]
    assert len(winners) == 1, out
    assert not (r.confirmed_by_owner and r.rejected_by_owner)
    assert r.confirmed_by_owner == (winners[0] == "confirmed") and r.rejected_by_owner == (winners[0] == "rejected")


def test_rate_lists_filter_by_state():
    s = InMemoryStore()
    ok, wait, no = material(s, confirmed_by_owner=True), material(s), material(s, rejected_by_owner=True)
    fok, fwait, fno = freight(s, confirmed_by_owner=True), freight(s), freight(s, rejected_by_owner=True)
    ids = lambda rs: {r.id for r in rs}  # noqa: E731
    assert ids(s.rates_for("ms angle")) == {ok.id}
    assert ids(s.rates_for("MS angle", include_unconfirmed=True)) == {ok.id, wait.id}
    assert ids(s.rates_for("MS angle", include_unconfirmed=True, include_rejected=True)) == {ok.id, wait.id, no.id}
    assert ids(s.rates_for("MS angle", include_rejected=True)) == {ok.id, no.id}
    assert ids(s.freight_rates()) == {fok.id}
    assert ids(s.freight_rates(include_unconfirmed=True)) == {fok.id, fwait.id}
    assert ids(s.freight_rates(include_unconfirmed=True, include_rejected=True)) == {fok.id, fwait.id, fno.id}


def test_run_recording_store_passes_rate_decisions_through():
    s = InMemoryStore()
    r = material(s)
    rec = api.deps.RunRecordingStore(s)
    assert rec.get_rate(r.id) is r and rec.decide_rate(r.id, False) == "rejected" and r.rejected_by_owner


# ================================================================ costing
def _costing_inputs(s, monkeypatch):
    """Run the real cost_enquiry tool; capture what it hands the engine."""
    import engine
    from agent.registry import ToolContext
    from agent.tools.math_tools import CostIn, cost_enquiry_tool
    seen = {}

    class Stop(Exception):
        pass

    def capture(enquiry, rates, freight_rates, *a, **kw):
        seen["rates"], seen["freight"] = list(rates), list(freight_rates)
        raise Stop

    monkeypatch.setattr(engine, "cost_enquiry", capture)
    e = Enquiry(id=s.new_id("enq"), buyer_id="b_pune", product="steel bracket", qty=500, place="Pune",
                created_at=datetime(2026, 12, 6, 10))
    s.add_enquiry(e)
    ev = AgentEvent(id="ev_x", kind=EventKind.enquiry_created, enquiry_id=e.id, created_at=datetime(2026, 12, 6, 10))
    ctx = ToolContext(run_id="run_x", event=ev, store=s, llm=None, settings=s.settings(), seen_numbers=set())
    with pytest.raises(Stop):
        cost_enquiry_tool(CostIn(enquiry_id=e.id), ctx)
    return seen


def test_rejected_material_and_freight_rates_are_never_costed(monkeypatch):
    s = api.deps._seeded_store()
    newer, f = material(s, rate="70.00"), freight(s)
    assert s.decide_rate(newer.id, False) == "rejected" and s.decide_rate(f.id, False) == "rejected"
    seen = _costing_inputs(s, monkeypatch)
    assert newer.id not in {r.id for r in seen["rates"]} and f.id not in {x.id for x in seen["freight"]}
    assert not any(r.rejected_by_owner for r in seen["rates"] + seen["freight"])


def test_rejecting_a_newer_quote_leaves_the_older_confirmed_quote_in_use(monkeypatch):
    from engine.cost import latest_per_supplier
    s = api.deps._seeded_store()
    (old,) = [r for r in s.rates if r.party_id == "s_sharma"]
    newer = material(s, rate="91.40", quoted=date(2026, 12, 5))
    before = latest_per_supplier(s.rates_for("MS angle"))  # an awaiting quote replaces nothing
    assert old in before and newer not in before
    s.decide_rate(newer.id, False)
    after = latest_per_supplier(s.rates_for("MS angle"))
    assert [r.id for r in after] == [r.id for r in before]  # the book is exactly as before the quote arrived
    assert old.id in {r.id for r in _costing_inputs(s, monkeypatch)["rates"]}


def test_a_confirmed_newer_quote_still_replaces_the_older_one():
    from engine.cost import latest_per_supplier
    s = api.deps._seeded_store()
    newer = material(s, quoted=date(2026, 12, 5))
    s.decide_rate(newer.id, True)
    assert [r.id for r in latest_per_supplier(s.rates_for("MS angle")) if r.party_id == "s_sharma"] == [newer.id]


# ================================================================ routes
@pytest.mark.parametrize("make", KINDS)
def test_confirm_route(store, events, make):
    r = make(store)
    assert c.post(f"/rates/{r.id}/confirm").json() == {"ok": True}
    assert c.post(f"/rates/{r.id}/confirm").status_code == 200  # repeat: idempotent
    assert c.post(f"/rates/{r.id}/reject").status_code == 409
    assert (r.confirmed_by_owner, r.rejected_by_owner) == (True, False) and events == []


@pytest.mark.parametrize("make", KINDS)
def test_reject_route(store, events, make):
    r = make(store)
    assert c.post(f"/rates/{r.id}/reject").json() == {"ok": True}
    assert c.post(f"/rates/{r.id}/reject").status_code == 200
    assert c.post(f"/rates/{r.id}/confirm").status_code == 409
    assert (r.confirmed_by_owner, r.rejected_by_owner) == (False, True)
    assert len(events) == 1 and events[0][1] is True  # one event, after the rejection was stored


def test_unknown_rate_routes_are_404(store, events):
    assert c.post("/rates/rate_missing/confirm").status_code == 404
    assert c.post("/rates/rate_missing/reject").status_code == 404
    assert events == []


def test_rates_route_shows_state_and_hides_rejected_by_default(store, events):
    wait, no = material(store), material(store)
    store.decide_rate(no.id, False)
    rows = {x["id"]: x for x in c.get("/rates").json()}
    assert wait.id in rows and no.id not in rows and rows[wait.id]["rejected_by_owner"] is False
    assert all("rejected_by_owner" in x and {"party_name", "landed_per_kg", "reliability", "stale"} <= set(x)
               for x in rows.values())
    with_no = {x["id"]: x for x in c.get("/rates", params={"include_rejected": "true"}).json()}
    assert with_no[no.id]["rejected_by_owner"] is True and with_no[no.id]["confirmed_by_owner"] is False
    confirmed_only = {x["id"] for x in c.get("/rates", params={"include_unconfirmed": "false"}).json()}
    assert wait.id not in confirmed_only and no.id not in confirmed_only


# ================================================================ WhatsApp Confirm / Wrong
def _items(s, *rates):
    return whatsapp.deliver_run_notifications(s, [], list(rates), [])


@pytest.mark.parametrize("make", KINDS)
def test_read_back_has_confirm_and_wrong_for_that_exact_rate(store, make):
    r = make(store)
    (e,) = _items(store, r)
    assert e["button_ids"] == (f"confirm_rate:{r.id}", f"reject_rate:{r.id}")
    assert whatsapp.transport_log()[-1]["buttons"] == ((f"confirm_rate:{r.id}", "Confirm"),
                                                       (f"reject_rate:{r.id}", "Wrong"))


@pytest.mark.parametrize("make", KINDS)
def test_decided_rates_get_no_new_read_back(store, make):
    r1, r2 = make(store), make(store)
    store.decide_rate(r1.id, False)
    store.decide_rate(r2.id, True)
    assert _items(store, r1, r2) == []


@pytest.mark.parametrize("make", KINDS)
def test_wrong_button_rejects_once_and_asks_the_owner(store, events, make):
    r = make(store)
    whatsapp.handle_button(OWNER, f"reject_rate:{r.id}")
    assert r.rejected_by_owner and not r.confirmed_by_owner
    ((ev, stored_first),) = events
    assert stored_first is True  # persisted before the agent ran
    assert ev.kind == EventKind.owner_message and ev.party_id is None and r.id in ev.text
    assert "wrong" in ev.text.lower() and "ask" in ev.text.lower()
    assert not any(ch.isdigit() for ch in ev.text.replace(r.id, ""))  # no invented figures
    whatsapp.handle_button(OWNER, f"reject_rate:{r.id}")  # repeat
    whatsapp.handle_button(OWNER, f"confirm_rate:{r.id}")  # conflicting old button
    assert len(events) == 1 and r.rejected_by_owner and not r.confirmed_by_owner


@pytest.mark.parametrize("make", KINDS)
def test_confirm_button_confirms_and_then_wrong_is_refused(store, events, make):
    r = make(store)
    whatsapp.handle_button(OWNER, f"confirm_rate:{r.id}")
    whatsapp.handle_button(OWNER, f"confirm_rate:{r.id}")
    whatsapp.handle_button(OWNER, f"reject_rate:{r.id}")
    assert (r.confirmed_by_owner, r.rejected_by_owner) == (True, False) and events == []


@pytest.mark.parametrize("button", ["confirm_rate", "reject_rate"])
def test_non_owner_buttons_change_nothing(store, events, button):
    r = material(store)
    whatsapp.handle_button(SUPPLIER, f"{button}:{r.id}")
    assert (r.confirmed_by_owner, r.rejected_by_owner) == (False, False) and events == []


def test_unknown_rate_buttons_change_nothing(store, events):
    whatsapp.handle_button(OWNER, "reject_rate:rate_missing")
    whatsapp.handle_button(OWNER, "confirm_rate:rate_missing")
    assert events == []


def test_wrong_button_runs_the_real_agent_once(monkeypatch, store):
    from agent.llm import FakeLLM
    monkeypatch.setattr(api.deps, "get_llm", lambda: FakeLLM([
        {"tool": "notify_owner", "input": {"text": "What was wrong with that rate?"}}]))
    r = material(store)
    whatsapp.handle_button(OWNER, f"reject_rate:{r.id}")
    whatsapp.handle_button(OWNER, f"reject_rate:{r.id}")
    assert store.owner_outbox == ["What was wrong with that rate?"] and len(store.runs) == 1


# ================================================================ follow-up agent run errors never undo a rejection
@pytest.fixture
def crashing_agent(monkeypatch, store):
    calls = []

    def boom(ev):
        calls.append(ev)
        raise RuntimeError(f"agent crashed {OWNER} {ev.text}")

    monkeypatch.setattr(api.deps, "process_event", boom)
    return calls


def _check_safe_log(caplog, r):
    assert "follow-up" in caplog.text and "RuntimeError" in caplog.text and r.id in caplog.text
    assert OWNER not in caplog.text and "agent crashed" not in caplog.text and "tapped Wrong" not in caplog.text


@pytest.mark.parametrize("make", KINDS)
def test_dashboard_rejection_stands_when_the_agent_run_fails(caplog, crashing_agent, store, make):
    caplog.set_level("DEBUG")
    r = make(store)
    res = c.post(f"/rates/{r.id}/reject")
    assert res.status_code == 200 and res.json() == {"ok": True}
    assert (r.confirmed_by_owner, r.rejected_by_owner) == (False, True) and len(crashing_agent) == 1
    _check_safe_log(caplog, r)
    assert c.post(f"/rates/{r.id}/reject").status_code == 200 and len(crashing_agent) == 1  # no second run
    assert c.post(f"/rates/{r.id}/confirm").status_code == 409
    assert (r.confirmed_by_owner, r.rejected_by_owner) == (False, True)


@pytest.mark.parametrize("make", KINDS)
def test_whatsapp_wrong_stands_when_the_agent_run_fails(caplog, crashing_agent, store, make):
    caplog.set_level("DEBUG")
    r = make(store)
    assert whatsapp.handle_button(OWNER, f"reject_rate:{r.id}") is None  # nothing raised into the webhook task
    assert r.rejected_by_owner and not r.confirmed_by_owner and len(crashing_agent) == 1
    _check_safe_log(caplog, r)
    whatsapp.handle_button(OWNER, f"reject_rate:{r.id}")
    whatsapp.handle_button(OWNER, f"confirm_rate:{r.id}")
    assert len(crashing_agent) == 1 and (r.confirmed_by_owner, r.rejected_by_owner) == (False, True)


def test_the_decision_function_returns_rejected_even_when_the_run_fails(crashing_agent, store):
    r = material(store)
    assert whatsapp.decide_rate(r.id, False) == "rejected"
    assert whatsapp.decide_rate(r.id, False) == "already_rejected" and len(crashing_agent) == 1