"""T3.4 + T4.1: delivery records, quote lifecycle, run status after decisions, current-costing checks at approval,
rate-request verification, and the /simulate routes. OWNER: Tarang.

Both stores (InMemoryStore, SqlStore on a temporary SQLite file). FakeLLM, WhatsApp dry run or a mocked send_text,
real network blocked, fake STT. Dates are pinned: nothing depends on the real clock.
"""
from __future__ import annotations

import threading
from datetime import date, datetime
from decimal import Decimal as D

import httpx
import pytest
from fastapi.testclient import TestClient

import api.deps
import api.main
from agent.llm import FakeLLM
from agent.store import InMemoryStore
from agent.templates import render
from api import approvals, whatsapp
from shared.models import (AgentEvent, ApprovalRequest, ApprovalStatus, Basis, DeliveryStatus, Enquiry, EventKind,
                           Rate)

OWNER, SUPPLIER, BUYER = "910000000099", "910000000001", "910000000021"  # fake demo numbers
UNIT = "Shree Ganesh Fabricators"
ENQ_DAY, DECIDE_DAY = date(2026, 12, 4), date(2026, 12, 5)
client = TestClient(api.main.app)


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k, v in {"WHATSAPP_DRY_RUN": "1", "USE_FAKE_LLM": "1", "STT_PROVIDER": "fake", "OWNER_PHONE": OWNER,
                 "UNIT_NAME": UNIT, "SIMULATE_ENABLED": "1"}.items():
        monkeypatch.setenv(k, v)

    def no_network(self, request):
        raise AssertionError(f"real network call attempted to {request.url.host}")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    monkeypatch.setattr(approvals, "_today", lambda: DECIDE_DAY)
    monkeypatch.setattr(api.main, "_today", lambda: DECIDE_DAY)
    monkeypatch.setattr(api.deps, "get_llm", lambda: FakeLLM([]))
    whatsapp._clear_transport_log()
    yield
    whatsapp._clear_transport_log()


@pytest.fixture(params=["memory", "sql"])
def store(request, tmp_path, monkeypatch):
    if request.param == "memory":
        s = api.deps._seeded_store()
    else:
        from api.store_sql import SqlStore
        s = SqlStore(f"sqlite:///{(tmp_path / 't34.db').as_posix()}", owner_phone=OWNER)
        s.seed()
    monkeypatch.setattr(api.deps, "get_store", lambda: s)
    monkeypatch.setattr(api.main, "get_store", lambda: s)
    yield s
    if request.param == "sql":
        s.close()


class LazyLLM(FakeLLM):
    """Tool inputs may be callables, filled in when the turn is played."""

    def chat(self, system, messages, tools):
        if self.script and isinstance(self.script[0], dict) and "input" in self.script[0]:
            self.script[0]["input"] = {k: (v() if callable(v) else v) for k, v in self.script[0]["input"].items()}
        return super().chat(system, messages, tools)


def run_agent(s, kind, script, *, day=ENQ_DAY, enquiry_id=None, text=None):
    api.deps.get_llm = lambda: LazyLLM(list(script))
    try:
        return api.deps.process_event(AgentEvent(id=s.new_id("ev"), kind=kind, enquiry_id=enquiry_id, text=text,
                                                 created_at=datetime.combine(day, datetime.min.time())))
    finally:
        api.deps.get_llm = lambda: FakeLLM([])


def quote_run(s, price="suggested", valid_days=3):
    """An enquiry of ENQ_DAY, costed and quoted by the agent (enquiry_created run). Returns (run, approval)."""
    eid = s.add_enquiry(Enquiry(id=s.new_id("enq"), buyer_id="b_auto", product="steel bracket", qty=500,
                                place="Pune", freight_payer="buyer", buyer_price=D("120"),
                                created_at=datetime.combine(ENQ_DAY, datetime.min.time())))

    def chosen():
        r = s.get_result(eid)
        return str(r.walk_away if price == "walk_away" else next(p.price for p in r.price_points if p.name == price))
    if price == "walk_away":
        # G14 (agent/loop.py): only a price the owner named may replace the suggested one, so the owner asks for it
        # after the enquiry is costed.
        run_agent(s, EventKind.enquiry_created, [{"tool": "cost_enquiry", "input": {"enquiry_id": eid}},
                                                 {"text": "costed"}], enquiry_id=eid)
        walk_away = chosen()
        run = run_agent(s, EventKind.owner_message, [
            {"tool": "notify_owner", "input": {"text": "Drafting the quote at your price."}},
            {"tool": "draft_quote", "input": {"enquiry_id": eid, "price_per_piece": walk_away,
                                              "valid_days": valid_days}}],
            text=f"quote {walk_away} per piece")
        assert run.status == "waiting_approval", run.final_text
        (a,) = [x for x in s.list_approvals("pending") if x.action == "send_quote" and x.args["enquiry_id"] == eid]
        assert a.args["price_per_piece"] == walk_away
        return run, a
    run = run_agent(s, EventKind.enquiry_created, [
        {"tool": "cost_enquiry", "input": {"enquiry_id": eid}},
        {"tool": "notify_owner", "input": {"text": "Enquiry costed. Drafting the quote."}},
        {"tool": "draft_quote", "input": {"enquiry_id": eid, "price_per_piece": chosen, "valid_days": valid_days}}],
        enquiry_id=eid)
    assert run.status == "waiting_approval", run.final_text
    (a,) = [x for x in s.list_approvals("pending") if x.action == "send_quote" and x.args["enquiry_id"] == eid]
    return run, a


def rates_run(s, parties=("s_sharma", "s_far"), qty_hint="2 tonne"):
    run = run_agent(s, EventKind.owner_message, [{"tool": "request_rates", "input": {
        "party_ids": list(parties), "material": "ms angle", "qty_hint": qty_hint}}], text="ask for rates")
    assert run.status == "waiting_approval", run.final_text
    return run, [a for a in s.list_approvals("pending") if a.run_id == run.id]


def decide(aid, approved=True):
    return client.post(f"/approvals/{aid}/decide", json={"approved": approved})


def run_status(s, run_id):
    return next(r.status for r in s.list_runs() if r.id == run_id)


def sent():
    return [e for e in whatsapp.transport_log() if e["to"] != whatsapp.mask_phone(OWNER)]


def fake_send(monkeypatch, outcome):
    calls = []

    def send(to, body, **kw):
        calls.append((to, body))
        if outcome == "accepted":
            return {"status": "sent", "message_id": "wamid.TEST123"}
        if outcome == "crash":
            raise RuntimeError("process died mid-send")
        raise whatsapp.OutboundError(f"WhatsApp text {outcome}: HTTP 400" if outcome == "failed"
                                     else f"WhatsApp text {outcome}: timed out", outcome)
    monkeypatch.setattr(whatsapp, "send_text", send)
    return calls


# ================================================================ delivery records
def test_dry_run_send_is_recorded_as_simulated_not_sent(store):
    run, a = quote_run(store)
    r = decide(a.id)
    assert r.status_code == 200 and r.json()["sent"] == {"dry_run": True}
    got = store.get_approval(a.id)
    assert got.delivery_status == DeliveryStatus.dry_run and got.delivery_message_id is None
    assert got.preview_text == a.preview_text and got.args == a.args and got.status == ApprovalStatus.approved
    (q,) = client.get("/quotes").json()
    assert q["status"] == "approved" and q["delivery_status"] == "dry_run"  # never "sent"


@pytest.mark.parametrize("outcome,code", [("accepted", 200), ("failed", 502), ("unknown", 502)])
def test_live_outcomes_are_persisted_once_and_never_resent(store, monkeypatch, outcome, code):
    run, a = quote_run(store)
    calls = fake_send(monkeypatch, outcome)
    assert decide(a.id).status_code == code
    assert decide(a.id).status_code == 409 and len(calls) == 1  # one attempt; a second approve sends nothing
    got = store.get_approval(a.id)
    assert got.status == ApprovalStatus.approved and got.delivery_status == DeliveryStatus(outcome)
    if outcome == "accepted":
        assert got.delivery_message_id == "wamid.TEST123" and got.delivery_error is None
        assert client.get("/quotes").json()[0]["status"] == "sent"
        assert run_status(store, run.id) == "done"
    else:
        assert got.delivery_message_id is None and outcome in got.delivery_error
        assert BUYER not in got.delivery_error and a.preview_text not in got.delivery_error
        assert client.get("/quotes").json()[0]["status"] == "approved"  # never presented as sent
        assert run_status(store, run.id) == "error"


def test_a_crash_after_the_send_claim_never_reads_as_nothing_sent(store, monkeypatch):
    run, a = quote_run(store)
    fake_send(monkeypatch, "crash")
    with pytest.raises(RuntimeError):
        decide(a.id)
    got = store.get_approval(a.id)
    assert got.status == ApprovalStatus.approved and got.delivery_status == DeliveryStatus.sending
    assert decide(a.id).status_code == 409  # never sent again
    assert client.get("/quotes").json()[0]["status"] == "approved"


def test_delivery_records_move_one_way_only(store):
    run, (a, b) = rates_run(store)
    assert not store.record_delivery(a.id, DeliveryStatus.sending)  # still pending: no claim
    store.decide_approval(a.id, ApprovalStatus.approved, "owner")
    assert store.record_delivery(a.id, DeliveryStatus.sending)
    assert not store.record_delivery(a.id, DeliveryStatus.sending)  # the one claim is taken
    assert not store.record_delivery(a.id, DeliveryStatus.refused)
    assert store.record_delivery(a.id, DeliveryStatus.accepted, message_id="wamid.1")
    assert not store.record_delivery(a.id, DeliveryStatus.failed, error="x")  # final stays final
    assert store.get_approval(a.id).delivery_status == DeliveryStatus.accepted
    store.decide_approval(b.id, ApprovalStatus.rejected, "owner")
    assert not store.record_delivery(b.id, DeliveryStatus.sending)
    assert store.record_delivery(b.id, DeliveryStatus.refused, error="blocked")


def test_add_approval_ignores_delivery_fields(store):
    a = ApprovalRequest(id=store.new_id("appr"), run_id="run_x", action="request_rates", args={},
                        preview_text="x", to_party_id="s_sharma", created_at=datetime(2026, 12, 6),
                        delivery_status=DeliveryStatus.accepted, delivery_message_id="wamid.FAKE")
    store.add_approval(a)
    got = store.get_approval(a.id)
    assert got.delivery_status is None and got.delivery_message_id is None


def test_concurrent_approvals_send_exactly_once(store, monkeypatch):
    run, a = quote_run(store)
    calls = fake_send(monkeypatch, "accepted")
    codes, gate = [], threading.Barrier(4)

    def go():
        gate.wait()
        codes.append(decide(a.id).status_code)
    threads = [threading.Thread(target=go) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(codes) == [200, 409, 409, 409] and len(calls) == 1
    assert store.get_approval(a.id).delivery_status == DeliveryStatus.accepted


def test_delivery_records_survive_a_restart(store, monkeypatch):
    if isinstance(store, InMemoryStore):
        pytest.skip("InMemoryStore keeps nothing across a restart by design")
    run, a = quote_run(store)
    fake_send(monkeypatch, "accepted")
    assert decide(a.id).status_code == 200
    from api.store_sql import SqlStore
    again = SqlStore(store.url, owner_phone=OWNER)
    try:
        got = again.get_approval(a.id)
        assert (got.delivery_status, got.delivery_message_id) == (DeliveryStatus.accepted, "wamid.TEST123")
        assert next(r.status for r in again.list_runs() if r.id == run.id) == "done"
    finally:
        again.close()


# ================================================================ run status after decisions
def test_a_run_waits_until_every_approval_is_decided(store):
    run, (a, b) = rates_run(store)
    assert decide(a.id).status_code == 200
    assert run_status(store, run.id) == "waiting_approval"  # b still pending
    assert decide(b.id, approved=False).status_code == 200
    assert run_status(store, run.id) == "done"
    assert [st.type.value for st in store.steps_for(run.id)][-1] == "final"  # the trace is unchanged


def test_a_failed_send_among_several_makes_the_run_an_error(store, monkeypatch):
    run, (a, b) = rates_run(store)
    assert decide(a.id).status_code == 200
    fake_send(monkeypatch, "failed")
    assert decide(b.id).status_code == 502
    assert run_status(store, run.id) == "error"


def test_a_refused_approval_makes_the_run_blocked(store, monkeypatch):
    run, a = quote_run(store)
    monkeypatch.setattr(approvals, "_today", lambda: date(2026, 12, 9))  # after valid_until
    assert decide(a.id).status_code == 422
    got = store.get_approval(a.id)
    assert got.status == ApprovalStatus.rejected and got.delivery_status == DeliveryStatus.refused
    assert "expired" in got.delivery_error and run_status(store, run.id) == "blocked"
    assert client.get("/quotes").json()[0]["status"] == "rejected" and sent() == []


@pytest.mark.parametrize("second,final", [("accepted", "done"), ("failed", "error")])
def test_a_run_is_not_settled_while_another_approval_is_still_sending(store, monkeypatch, second, final):
    """Two approvals of one run: A finishes while B is still in its send. A must not settle the run (B is `sending`);
    B's own settlement does, with B's real outcome."""
    run, (a, b) = rates_run(store)
    in_send, release, calls = threading.Event(), threading.Event(), []

    def send(to, body, **kw):
        calls.append(body)
        if body == b.preview_text:
            in_send.set()
            assert release.wait(10)
            if second == "failed":
                raise whatsapp.OutboundError("WhatsApp text failed: HTTP 400", "failed")
        return {"status": "sent", "message_id": f"wamid.{len(calls)}"}
    monkeypatch.setattr(whatsapp, "send_text", send)
    codes = {}
    t = threading.Thread(target=lambda: codes.setdefault("b", decide(b.id).status_code))
    t.start()
    assert in_send.wait(10)
    assert store.get_approval(b.id).delivery_status == DeliveryStatus.sending
    assert decide(a.id).status_code == 200
    assert run_status(store, run.id) == "waiting_approval"  # B unresolved: no premature "error"
    release.set()
    t.join(10)
    assert codes["b"] == (200 if second == "accepted" else 502) and len(calls) == 2
    assert run_status(store, run.id) == final


def test_an_approved_message_without_a_record_yet_does_not_settle_the_run(store):
    run, (a, b) = rates_run(store)
    store.decide_approval(b.id, ApprovalStatus.approved, "owner")  # decided, send not claimed yet
    assert decide(a.id).status_code == 200
    assert run_status(store, run.id) == "waiting_approval"
    assert approvals.settle_run(store, run.id) is None


def test_a_refusal_recorded_after_an_earlier_settlement_still_blocks_the_run(store):
    """The refusal path writes rejected, then `refused`. A settlement in between sees an owner rejection ("done");
    the refusal's own settlement afterwards must raise it to "blocked", and nothing ever lowers it."""
    run, (a, b) = rates_run(store)
    store.decide_approval(b.id, ApprovalStatus.rejected, "owner_dashboard")  # step 1 of a refusal
    assert decide(a.id).status_code == 200
    assert run_status(store, run.id) == "done"
    assert store.record_delivery(b.id, DeliveryStatus.refused, error="blocked by G7")  # step 2
    assert approvals.settle_run(store, run.id) == "blocked"
    assert approvals.settle_run(store, run.id) is None and run_status(store, run.id) == "blocked"


@pytest.mark.parametrize("action", ["send_message", "award_order"])  # allowed by the model, made by no tool
def test_an_unsupported_action_is_refused_and_never_sent(store, monkeypatch, action):
    calls = fake_send(monkeypatch, "accepted")
    a = ApprovalRequest(id=store.new_id("appr"), run_id="run_x", action=action, args={}, to_party_id="s_sharma",
                        preview_text="Namaste Sharma Steel ji, please call us.", created_at=datetime(2026, 12, 5))
    store.add_approval(a)
    r = decide(a.id)
    assert r.status_code == 422 and "cannot be verified" in r.json()["detail"] and calls == []
    got = store.get_approval(a.id)
    assert got.status == ApprovalStatus.rejected and got.delivery_status == DeliveryStatus.refused
    assert decide(a.id).status_code == 409 and calls == []


def test_the_followup_event_failing_keeps_the_decision_and_the_send(store, monkeypatch):
    run, a = quote_run(store)
    calls = fake_send(monkeypatch, "accepted")
    real = api.deps.process_event

    def boom(ev):
        if ev.kind == EventKind.approval_decided:
            raise RuntimeError("agent down")
        return real(ev)
    monkeypatch.setattr(api.deps, "process_event", boom)
    assert decide(a.id).status_code == 200 and len(calls) == 1
    assert store.get_approval(a.id).delivery_status == DeliveryStatus.accepted
    assert run_status(store, run.id) == "done"


# ================================================================ quote safety at approval time (current costing)
def test_a_raised_floor_after_drafting_refuses_a_walk_away_quote(store):
    run, a = quote_run(store, price="walk_away")
    assert client.put("/settings", json={"floor_pct": "0.18", "target_pct": "0.21"}).status_code == 200
    r = decide(a.id)
    assert r.status_code == 422 and "G5" in r.json()["detail"] and "walk-away" in r.json()["detail"]
    assert store.get_approval(a.id).status == ApprovalStatus.rejected and sent() == []


def test_a_lowered_floor_still_lets_a_valid_quote_go(store):
    run, a = quote_run(store)
    assert client.put("/settings", json={"floor_pct": "0.10"}).status_code == 200
    assert decide(a.id).status_code == 200 and len(sent()) == 1
    assert sent()[0]["body"] == a.preview_text  # never rewritten or repriced


def test_a_best_rate_that_went_stale_since_drafting_refuses_the_quote(store, monkeypatch):
    store.add_rate(Rate(party_id="s_new", material="MS angle", rate_per_kg_ex_gst=D("70"), gst_pct=D("18"),
                        basis=Basis.delivered, quoted_on=ENQ_DAY, valid_until=ENQ_DAY, confirmed_by_owner=True))
    run, a = quote_run(store)  # drafted on ENQ_DAY: that rate is fresh and the best
    r = decide(a.id)  # decided the next day: it is stale now
    assert r.status_code == 422 and "G8" in r.json()["detail"] and sent() == []


def test_the_current_walk_away_is_checked_even_when_the_stored_result_is_older(store, monkeypatch):
    """Settings changed by a path that did not re-cost (e.g. save_settings directly): the stored result is old, the
    decision-time re-cost is not, and G5 uses the current one."""
    run, a = quote_run(store, price="walk_away")
    store.save_settings(store.settings().model_copy(update={"floor_pct": D("0.18"), "target_pct": D("0.21")}))
    r = decide(a.id)
    assert r.status_code == 422 and "G5" in r.json()["detail"] and "today's rates and settings" in r.json()["detail"]
    assert sent() == []


def test_a_quote_whose_enquiry_cannot_be_costed_now_is_refused(store, monkeypatch):
    run, a = quote_run(store)
    from api import main
    monkeypatch.setattr(main, "recost_enquiries", lambda s, ids, today, settings=None: {
        "results": {}, "failed": {ids[0]: "missing: rate"}})
    r = decide(a.id)
    assert r.status_code == 422 and "cannot be costed" in r.json()["detail"] and sent() == []


@pytest.mark.parametrize("valid_until", ["2026-12-04", "2026-12-12", "2026-12-30"])  # day 0, day 8, far out
def test_a_validity_outside_1_to_7_days_of_the_enquiry_is_refused(store, monkeypatch, valid_until):
    run, a = quote_run(store)
    forged = a.model_copy(update={"id": store.new_id("appr"), "args": {**a.args, "valid_until": valid_until},
                                  "preview_text": a.preview_text.replace("2026-12-07", valid_until)})
    store.add_approval(forged)
    monkeypatch.setattr(approvals, "_today", lambda: date(2026, 12, 4))  # not expired: only the range refuses it
    r = decide(forged.id)
    assert r.status_code == 422 and "1 to 7 days" in r.json()["detail"] and sent() == []


def test_an_unverifiable_stored_quote_is_refused(store):
    run, a = quote_run(store)
    forged = a.model_copy(update={"id": store.new_id("appr"),
                                  "preview_text": a.preview_text.replace("Reply YES", "Reply OK")})
    store.add_approval(forged)
    r = decide(forged.id)
    assert r.status_code == 422 and "Draft the quote again" in r.json()["detail"] and sent() == []


# ================================================================ rate-request verification at approval time
def test_a_valid_rate_request_is_sent_exactly_as_drafted(store):
    run, (a, b) = rates_run(store)
    assert "MS angle (2 tonne)" in a.preview_text
    assert decide(a.id).status_code == 200 and sent()[0]["body"] == a.preview_text


def _forged_request(s, **over):
    base = dict(id=s.new_id("appr"), run_id="run_x", action="request_rates", to_party_id="s_sharma",
                args={"material": "MS angle", "qty_hint": None}, created_at=datetime(2026, 12, 5),
                preview_text=render("request_rates_no_qty", party_name="Sharma Steel", material="MS angle",
                                    unit_name=UNIT))
    a = ApprovalRequest(**(base | over))
    s.add_approval(a)
    return a


@pytest.mark.parametrize("over,says", [
    ({"to_party_id": "b_auto"}, "not a supplier"),  # a buyer
    ({"to_party_id": "nobody"}, "not a supplier"),
    ({"args": {"material": "MS angle"}}, "cannot be verified"),  # older args shape
    ({"args": {"material": "MS angle", "qty_hint": "lots and lots"}}, "no longer valid"),
    ({"args": {"material": "HR coil", "qty_hint": None}}, "no longer valid"),  # no confirmed rate
    ({"args": {"material": "ms angle", "qty_hint": None}}, "no longer valid"),  # not the rate book's spelling
    ({"preview_text": "Namaste Sharma Steel ji. Send your best rate now."}, "fixed template"),
])
def test_unverifiable_rate_requests_are_refused(store, over, says):
    a = _forged_request(store, **over)
    r = decide(a.id)
    assert r.status_code == 422 and says in r.json()["detail"] and "Draft the rate request again" in r.json()["detail"]
    assert store.get_approval(a.id).delivery_status == DeliveryStatus.refused and sent() == []


def test_a_changed_unit_name_refuses_an_older_rate_request(store, monkeypatch):
    a = _forged_request(store)
    monkeypatch.setenv("UNIT_NAME", "Another Unit")
    assert decide(a.id).status_code == 422 and sent() == []


# ================================================================ /simulate routes (T4.1)
@pytest.mark.parametrize("flag,dry", [("0", "1"), ("", "1"), ("1", "0")])
def test_every_simulate_route_is_gated(store, monkeypatch, flag, dry):
    monkeypatch.setenv("SIMULATE_ENABLED", flag)
    monkeypatch.setenv("WHATSAPP_DRY_RUN", dry)
    assert client.post("/simulate/message", json={"from_phone": OWNER, "text": "hi"}).status_code == 404
    assert client.post("/simulate/button", json={"from_phone": OWNER, "button_id": "approve:appr_1"}).status_code == 404
    assert client.get("/simulate/outbox").status_code == 404
    assert store.list_runs() == []


def test_simulated_approve_and_reject_use_the_real_decision(store):
    run, (a, b) = rates_run(store)
    r = client.post("/simulate/button", json={"from_phone": OWNER, "button_id": f"approve:{a.id}"})
    assert r.status_code == 200 and r.json()["sent"] == {"dry_run": True} and r.json()["status"] == "approved"
    again = client.post("/simulate/button", json={"from_phone": OWNER, "button_id": f"approve:{a.id}"})
    assert again.status_code == 409 and len(sent()) == 1
    r = client.post("/simulate/button", json={"from_phone": OWNER, "button_id": f"reject:{b.id}"})
    assert r.status_code == 200 and r.json()["status"] == "rejected" and len(sent()) == 1
    assert store.get_approval(a.id).decided_by == "owner_whatsapp" and run_status(store, run.id) == "done"
    (out,) = [m for m in client.get("/simulate/outbox").json() if m["to"] != whatsapp.mask_phone(OWNER)]
    assert out["body"] == a.preview_text


def test_simulated_refusal_is_a_422_like_the_dashboard(store, monkeypatch):
    run, a = quote_run(store)
    monkeypatch.setattr(approvals, "_today", lambda: date(2026, 12, 9))
    r = client.post("/simulate/button", json={"from_phone": OWNER, "button_id": f"approve:{a.id}"})
    assert r.status_code == 422 and "expired" in r.json()["detail"] and sent() == []


def test_simulated_rate_buttons(store):
    from shared.models import Rate as R
    staged = [store.add_rate(R(party_id="s_sharma", material="MS angle", rate_per_kg_ex_gst=D("84.20"),
                               gst_pct=D("18"), basis=Basis.delivered, quoted_on=ENQ_DAY,
                               valid_until=date(2026, 12, 11))) for _ in range(2)]
    r = client.post("/simulate/button", json={"from_phone": OWNER, "button_id": f"confirm_rate:{staged[0]}"})
    assert r.status_code == 200 and r.json()["outcome"] == "confirmed"
    r = client.post("/simulate/button", json={"from_phone": OWNER, "button_id": f"reject_rate:{staged[1]}"})
    assert r.status_code == 200 and r.json()["outcome"] == "rejected"
    r = client.post("/simulate/button", json={"from_phone": OWNER, "button_id": f"reject_rate:{staged[0]}"})
    assert r.status_code == 409 and store.get_rate(staged[0]).confirmed_by_owner  # conflict: unchanged
    assert client.post("/simulate/button", json={"from_phone": OWNER,
                                                 "button_id": "confirm_rate:rate_404"}).status_code == 404


@pytest.mark.parametrize("button", ["approve:", "launch:appr_1", "approve:appr 1", "approve", ""])
def test_malformed_buttons_are_refused(store, button):
    r = client.post("/simulate/button", json={"from_phone": OWNER, "button_id": button})
    assert r.status_code == 422 and sent() == []


def test_only_the_owner_can_press_buttons(store):
    run, (a, b) = rates_run(store)
    r = client.post("/simulate/button", json={"from_phone": SUPPLIER, "button_id": f"approve:{a.id}"})
    assert r.status_code == 403 and store.get_approval(a.id).status == ApprovalStatus.pending and sent() == []


def test_simulated_text_and_voice_take_the_real_path(store, monkeypatch):
    seen = []
    real = api.deps.process_event
    monkeypatch.setattr(api.deps, "process_event", lambda ev: seen.append(ev) or real(ev))
    r = client.post("/simulate/message", json={"from_phone": SUPPLIER, "text": "MS angle 83.10 delivered"})
    assert r.status_code == 200 and r.json()["run_id"]
    from agent.evals.fixtures import FAKE_TRANSCRIPTS
    v = client.post("/simulate/message", json={"from_phone": SUPPLIER, "media_id": "demo_voice_sharma"})
    assert v.status_code == 200
    assert store.get_raw_input(v.json()["raw_input_id"]).text == FAKE_TRANSCRIPTS["demo_voice_sharma"]
    assert [e.kind for e in seen] == [EventKind.inbound_message, EventKind.inbound_message]
    assert seen[0].party_id == "s_sharma" and seen[1].text == FAKE_TRANSCRIPTS["demo_voice_sharma"]


def test_a_real_stt_provider_gets_no_fake_transcript(store, monkeypatch):
    monkeypatch.setenv("STT_PROVIDER", "sarvam")
    monkeypatch.setattr(api.deps, "process_event", lambda ev: type("R", (), {"id": "run_x", "status": "done"})())
    v = client.post("/simulate/message", json={"from_phone": SUPPLIER, "media_id": "demo_voice_sharma"})
    assert v.status_code == 200 and store.get_raw_input(v.json()["raw_input_id"]).text is None


# ================================================================ M4: the agent unavailable (no Gemini key)
REAL_GET_LLM = api.deps.get_llm  # captured at import, before any test replaces it
ENQ_BODY = {"buyer_id": "b_auto", "product": "steel bracket", "qty": 500, "place": "Pune", "freight_payer": "buyer"}
SIM_TEXT = {"from_phone": SUPPLIER, "text": "MS angle 83.10 delivered"}


def agent_off(monkeypatch):
    """Real-agent mode (no USE_FAKE_LLM) with no Gemini key: a server started without its .env."""
    monkeypatch.delenv("USE_FAKE_LLM", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(api.deps, "get_llm", REAL_GET_LLM)
    api.deps._real_llm.cache_clear()


def test_without_a_gemini_key_agent_routes_answer_503_and_store_nothing(store, monkeypatch):
    agent_off(monkeypatch)
    saved = []
    monkeypatch.setattr(store, "save_raw_input", saved.append)
    runs, enquiries = len(store.list_runs()), len(store.list_enquiries())
    origin = {"Origin": "http://localhost:3000"}
    for r in (client.post("/simulate/message", json=SIM_TEXT, headers=origin),
              client.post("/enquiries", json=ENQ_BODY, headers=origin)):
        assert r.status_code == 503 and "GEMINI_API_KEY" in r.json()["detail"]
        assert r.headers["access-control-allow-origin"] == "*"  # the dashboard can read it: not a "network error"
        assert "Traceback" not in r.text
    assert saved == [] and len(store.list_runs()) == runs and len(store.list_enquiries()) == enquiries
    with pytest.raises(api.deps.AgentUnavailable):
        api.deps.get_llm()  # never a silent FakeLLM
    for path in ("/health", "/runs", "/approvals", "/quotes", "/rates", "/enquiries", "/settings", "/owner/outbox"):
        assert client.get(path).status_code == 200, path


def test_a_client_that_fails_to_start_is_a_503_without_its_message(store, monkeypatch):
    agent_off(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "test-not-a-real-key")
    import agent.llm

    def broken():
        raise RuntimeError("provider said: key test-not-a-real-key rejected")
    monkeypatch.setattr(agent.llm, "ClaudeLLM", broken)
    r = client.post("/simulate/message", json=SIM_TEXT)
    assert r.status_code == 503 and "RuntimeError" in r.json()["detail"]
    assert "test-not-a-real-key" not in r.text and "provider said" not in r.text


def test_fake_llm_mode_needs_no_credentials(store, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(api.deps, "get_llm", REAL_GET_LLM)  # USE_FAKE_LLM=1 (env fixture)
    assert isinstance(api.deps.get_llm(), FakeLLM)
    assert client.post("/simulate/message", json=SIM_TEXT).status_code == 200
    assert client.post("/enquiries", json=ENQ_BODY).status_code == 200


@pytest.mark.parametrize("approved", [True, False])
def test_owner_approval_decisions_do_not_need_the_agent(store, monkeypatch, approved):
    run, a = quote_run(store)
    runs = len(store.list_runs())
    agent_off(monkeypatch)
    r = decide(a.id, approved)
    assert r.status_code == 200 and r.json()["status"] == ("approved" if approved else "rejected")
    assert len(sent()) == (1 if approved else 0)
    assert decide(a.id, approved).status_code == 409 and len(sent()) == (1 if approved else 0)  # never sent again
    assert run_status(store, run.id) == "done" and len(store.list_runs()) == runs  # no follow-up run started


@pytest.mark.parametrize("outcome, code", [("accepted", 200), ("failed", 502)])
def test_a_send_outcome_stands_when_the_followup_cannot_start(store, monkeypatch, outcome, code):
    run, a = quote_run(store)
    calls = fake_send(monkeypatch, outcome)
    agent_off(monkeypatch)
    assert decide(a.id).status_code == code and len(calls) == 1
    assert store.get_approval(a.id).delivery_status == DeliveryStatus(outcome)
    assert decide(a.id).status_code == 409 and len(calls) == 1


def test_rate_decisions_do_not_need_the_agent(store, monkeypatch):
    ids = [store.add_rate(Rate(party_id="s_sharma", material="MS angle", rate_per_kg_ex_gst=D("84.20"),
                               gst_pct=D("18"), basis=Basis.delivered, quoted_on=DECIDE_DAY, valid_until=DECIDE_DAY))
           for _ in range(2)]
    agent_off(monkeypatch)
    assert client.post(f"/rates/{ids[0]}/confirm").status_code == 200
    assert client.post(f"/rates/{ids[1]}/reject").status_code == 200  # its follow-up run cannot start: logged only
    assert store.get_rate(ids[0]).confirmed_by_owner and store.get_rate(ids[1]).rejected_by_owner


def test_owner_buttons_do_not_need_the_agent(store, monkeypatch):
    run, (a, b) = rates_run(store)
    ids = [store.add_rate(Rate(party_id="s_sharma", material="MS angle", rate_per_kg_ex_gst=D("84.20"),
                               gst_pct=D("18"), basis=Basis.delivered, quoted_on=DECIDE_DAY, valid_until=DECIDE_DAY))
           for _ in range(2)]
    agent_off(monkeypatch)

    def press(button):
        return client.post("/simulate/button", json={"from_phone": OWNER, "button_id": button})
    assert press(f"approve:{a.id}").status_code == 200 and len(sent()) == 1
    assert press(f"reject:{b.id}").status_code == 200
    assert press(f"approve:{a.id}").status_code == 409 and len(sent()) == 1  # never sent again
    assert press(f"confirm_rate:{ids[0]}").status_code == 200 and press(f"reject_rate:{ids[1]}").status_code == 200
    assert store.get_rate(ids[0]).confirmed_by_owner and store.get_rate(ids[1]).rejected_by_owner
    assert run_status(store, run.id) == "done" and run_text(store, run.id).startswith("Approvals settled:")


def test_a_webhook_message_is_kept_and_logged_when_the_agent_is_unavailable(store, monkeypatch, caplog):
    """Meta already got its 200 and will not redeliver: the message is stored, no run starts, the log is masked."""
    agent_off(monkeypatch)
    runs = len(store.list_runs())
    real_save, saved = store.save_raw_input, []
    monkeypatch.setattr(store, "save_raw_input", lambda raw: saved.append(raw) or real_save(raw))
    whatsapp._run_safely("inbound", (SUPPLIER, "MS angle 83.10 delivered", None, "text"))  # the background task
    assert len(saved) == 1 and len(store.list_runs()) == runs
    assert "AgentUnavailable" in caplog.text and SUPPLIER not in caplog.text


# ================================================================ M6: a settled run's final_text
QUOTE_TO = "quote to Pune Auto Components"


def run_text(s, run_id):
    return next(r.final_text for r in s.list_runs() if r.id == run_id)


def test_a_dry_run_approval_settles_the_run_text_and_keeps_its_steps(store):
    run, a = quote_run(store)
    assert run_text(store, run.id) == f"Waiting for your approval: {QUOTE_TO} ({a.id})."
    steps = [st.model_dump() for st in store.steps_for(run.id)]
    assert decide(a.id).status_code == 200
    assert run_status(store, run.id) == "done"
    assert run_text(store, run.id) == (f"Approvals settled: {QUOTE_TO} ({a.id}) approved; dry run, the message was "
                                       "not actually sent.")
    assert [st.model_dump() for st in store.steps_for(run.id)] == steps  # the trace is history: unchanged


def test_whatsapp_acceptance_is_not_reported_as_delivery(store, monkeypatch):
    run, a = quote_run(store)
    fake_send(monkeypatch, "accepted")
    assert decide(a.id).status_code == 200
    assert run_text(store, run.id) == (f"Approvals settled: {QUOTE_TO} ({a.id}) approved; WhatsApp accepted the "
                                       "message (delivery to the recipient is not confirmed).")


def test_an_owner_rejection_settles_the_run_text(store):
    run, a = quote_run(store)
    assert decide(a.id, approved=False).status_code == 200
    assert run_status(store, run.id) == "done"
    assert run_text(store, run.id) == f"Approvals settled: {QUOTE_TO} ({a.id}) rejected by you, not sent."


def test_a_refusal_at_approval_settles_the_run_as_blocked(store):
    run, a = quote_run(store, price="walk_away")
    assert client.put("/settings", json={"floor_pct": "0.18", "target_pct": "0.21"}).status_code == 200
    assert decide(a.id).status_code == 422 and sent() == []
    assert run_status(store, run.id) == "blocked"
    assert run_text(store, run.id) == (f"Blocked at approval: {QUOTE_TO} ({a.id}) refused by the approval-time "
                                       "check, not sent.")


@pytest.mark.parametrize("outcome, words", [("failed", "approved but NOT sent: WhatsApp did not accept it"),
                                            ("unknown", "approved, but delivery is uncertain")])
def test_a_failed_or_uncertain_send_settles_the_run_as_needing_attention(store, monkeypatch, outcome, words):
    run, a = quote_run(store)
    fake_send(monkeypatch, outcome)
    assert decide(a.id).status_code == 502
    assert run_status(store, run.id) == "error"
    text = run_text(store, run.id)
    assert text.startswith(f"Needs your attention: {QUOTE_TO} ({a.id}) {words}")
    assert "accepted" not in text and "dry run" not in text


def test_a_run_with_several_approvals_keeps_waiting_until_all_are_settled(store):
    run, (a, b) = rates_run(store)
    waiting = run_text(store, run.id)
    assert waiting.startswith("Waiting for your approval:")
    assert decide(a.id).status_code == 200
    assert run_status(store, run.id) == "waiting_approval" and run_text(store, run.id) == waiting
    assert decide(b.id, approved=False).status_code == 200
    name = {"s_sharma": "Sharma Steel", "s_far": "Raipur Ispat"}
    assert run_status(store, run.id) == "done"
    assert run_text(store, run.id) == (
        f"Approvals settled: rate request to {name[a.to_party_id]} ({a.id}) approved; dry run, the message was not "
        f"actually sent; rate request to {name[b.to_party_id]} ({b.id}) rejected by you, not sent.")


def test_repeated_settlement_is_a_no_op_and_never_softens_an_error(store, monkeypatch):
    run, (a, b) = rates_run(store)
    fake_send(monkeypatch, "failed")
    store.decide_approval(b.id, ApprovalStatus.rejected, "owner_dashboard")  # step 1 of a refusal of B
    assert decide(a.id).status_code == 502
    assert run_status(store, run.id) == "error" and f"({b.id}) rejected by you" in run_text(store, run.id)
    assert store.record_delivery(b.id, DeliveryStatus.refused, error="blocked by G7")  # step 2
    assert approvals.settle_run(store, run.id) == "error"  # same status; B's line corrected
    text = run_text(store, run.id)
    assert text.startswith("Needs your attention: rate request to ") and f"({a.id}) approved but NOT sent" in text
    assert f"({b.id}) refused by the approval-time check, not sent." in text
    assert approvals.settle_run(store, run.id) is None and run_text(store, run.id) == text
    assert run_status(store, run.id) == "error"


def test_a_note_before_the_waiting_line_is_kept_when_the_run_settles(store):
    run, a = quote_run(store)
    store.save_run(run.model_copy(update={"final_text": f"Rate NOT saved: missing: basis. {run.final_text}"}))
    assert decide(a.id, approved=False).status_code == 200
    assert run_text(store, run.id) == (f"Rate NOT saved: missing: basis. Approvals settled: {QUOTE_TO} ({a.id}) "
                                       "rejected by you, not sent.")


def test_the_settled_text_survives_a_sqlite_restart(tmp_path, monkeypatch):
    from api.store_sql import SqlStore
    url = f"sqlite:///{(tmp_path / 'm6.db').as_posix()}"
    s = SqlStore(url, owner_phone=OWNER)
    s.seed()
    monkeypatch.setattr(api.deps, "get_store", lambda: s)
    monkeypatch.setattr(api.main, "get_store", lambda: s)
    run, a = quote_run(s)
    assert decide(a.id).status_code == 200
    expected = run_text(s, run.id)
    s.close()
    again = SqlStore(url, owner_phone=OWNER)
    try:
        assert expected.startswith("Approvals settled:") and run_text(again, run.id) == expected
        assert run_status(again, run.id) == "done"
    finally:
        again.close()


# ================================================================ databases from before T3.4
def test_a_database_from_before_t34_opens_and_reports_old_approvals_honestly(tmp_path, monkeypatch):
    from api.store_sql import SqlStore, approval_deliveries
    url = f"sqlite:///{(tmp_path / 'old.db').as_posix()}"
    s = SqlStore(url, owner_phone=OWNER)
    s.seed()
    eid = s.add_enquiry(Enquiry(id="enq_old", buyer_id="b_auto", product="steel bracket", qty=500, place="Pune",
                                freight_payer="buyer", created_at=datetime(2026, 12, 4)))
    old = ApprovalRequest(id="appr_old", run_id="run_old", action="send_quote", to_party_id="b_auto",
                          args={"enquiry_id": eid, "price_per_piece": "126.73", "valid_until": "2026-12-07"},
                          preview_text="an older quote", created_at=datetime(2026, 12, 4))
    s.add_approval(old)
    s.decide_approval("appr_old", ApprovalStatus.approved, "owner_dashboard")  # approved before T3.4 existed
    approval_deliveries.drop(s.engine)  # what that database looks like
    s.close()
    again = SqlStore(url, owner_phone=OWNER)  # only the new table is created; nothing else changes
    monkeypatch.setattr(api.main, "get_store", lambda: again)
    monkeypatch.setattr(api.deps, "get_store", lambda: again)
    try:
        got = again.get_approval("appr_old")
        assert got.status == ApprovalStatus.approved and got.delivery_status is None  # unknown, not "sent"
        (q,) = client.get("/quotes").json()
        assert q["status"] == "approved" and q["delivery_status"] is None
        assert again.rates_for("MS angle") and again.get_enquiry("enq_old").qty == 500
    finally:
        again.close()
