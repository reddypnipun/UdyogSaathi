"""Assisted WhatsApp batch 2: manual outbound delivery (WHATSAPP_OUTBOUND_MODE=manual, api/manual.py). OWNER: Tarang.

Both stores (InMemoryStore, SqlStore on a temporary SQLite file). FakeLLM, real agent tools and engine, real network
blocked, dates pinned. The registered contact numbers below are made-up test values, never real numbers.
"""
from __future__ import annotations

import threading
from datetime import date, datetime
from decimal import Decimal as D
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import api.deps
import api.main
from agent.llm import FakeLLM
from agent.store import delivery_move_allowed
from api import approvals, manual, whatsapp
from shared.models import (AgentEvent, ApprovalRequest, ApprovalStatus, Basis, DeliveryStatus, Enquiry, EventKind,
                           Rate)

OWNER = "910000000099"  # fake demo numbers
BUYER_CONTACT, SHARMA_CONTACT, FAR_CONTACT = "910000009021", "910000009001", "910000009002"  # made-up test contacts
CONTACTS = f"b_auto={BUYER_CONTACT},s_sharma={SHARMA_CONTACT},s_far={FAR_CONTACT}"
SEED_NUMBERS = {"910000000021", "910000000001", "910000000002", "910000000003"}
UNIT = "Shree Ganesh Fabricators"
ENQ_DAY, DECIDE_DAY = date(2026, 12, 4), date(2026, 12, 5)
LOCAL = "http://127.0.0.1:8000"
client = TestClient(api.main.app, base_url=LOCAL)  # as the dashboard and a local CLI address the demo server


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k, v in {"WHATSAPP_DRY_RUN": "1", "USE_FAKE_LLM": "1", "STT_PROVIDER": "fake", "OWNER_PHONE": OWNER,
                 "UNIT_NAME": UNIT, "SIMULATE_ENABLED": "1", "WHATSAPP_OUTBOUND_MODE": "manual",
                 "MANUAL_WHATSAPP_CONTACTS": CONTACTS}.items():
        monkeypatch.setenv(k, v)

    def no_network(self, request):
        raise AssertionError(f"real network call attempted to {request.url.host}")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    monkeypatch.setattr(approvals, "_today", lambda: DECIDE_DAY)
    monkeypatch.setattr(api.main, "_today", lambda: DECIDE_DAY)
    monkeypatch.setattr(api.deps, "get_llm", lambda: FakeLLM([]))

    def never_send(*a, **k):
        raise AssertionError("send_text must never be called in manual mode")
    monkeypatch.setattr(whatsapp, "send_text", never_send)
    whatsapp._clear_transport_log()
    manual._reset()
    yield
    manual._reset()
    whatsapp._clear_transport_log()


@pytest.fixture(params=["memory", "sql"])
def store(request, tmp_path, monkeypatch):
    url = None
    if request.param == "memory":
        s = api.deps._seeded_store()
    else:
        from api.store_sql import SqlStore
        url = f"sqlite:///{(tmp_path / 'manual.db').as_posix()}"
        s = SqlStore(url, owner_phone=OWNER)
        s.seed()
    s.url = url  # for the persistence test
    monkeypatch.setattr(api.deps, "get_store", lambda: s)
    monkeypatch.setattr(api.main, "get_store", lambda: s)
    yield s
    if request.param == "sql":
        s.close()


class LazyLLM(FakeLLM):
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


def quote_run(s, price="suggested"):
    """An enquiry of ENQ_DAY from b_auto, costed and quoted by the agent. Returns (run, approval)."""
    eid = s.add_enquiry(Enquiry(id=s.new_id("enq"), buyer_id="b_auto", product="steel bracket", qty=500,
                                place="Pune", freight_payer="buyer", buyer_price=D("120"),
                                created_at=datetime.combine(ENQ_DAY, datetime.min.time())))

    def chosen():
        r = s.get_result(eid)
        return str(r.walk_away if price == "walk_away" else next(p.price for p in r.price_points if p.name == price))
    if price == "walk_away":
        run_agent(s, EventKind.enquiry_created, [{"tool": "cost_enquiry", "input": {"enquiry_id": eid}},
                                                 {"text": "costed"}], enquiry_id=eid)
        walk_away = chosen()
        run = run_agent(s, EventKind.owner_message, [
            {"tool": "notify_owner", "input": {"text": "Drafting the quote at your price."}},
            {"tool": "draft_quote", "input": {"enquiry_id": eid, "price_per_piece": walk_away}}],
            text=f"quote {walk_away} per piece")
    else:
        run = run_agent(s, EventKind.enquiry_created, [
            {"tool": "cost_enquiry", "input": {"enquiry_id": eid}},
            {"tool": "notify_owner", "input": {"text": "Enquiry costed. Drafting the quote."}},
            {"tool": "draft_quote", "input": {"enquiry_id": eid, "price_per_piece": chosen}}], enquiry_id=eid)
    assert run.status == "waiting_approval", run.final_text
    (a,) = [x for x in s.list_approvals("pending") if x.action == "send_quote" and x.args["enquiry_id"] == eid]
    return run, a


def rates_run(s, parties=("s_sharma", "s_far")):
    run = run_agent(s, EventKind.owner_message, [{"tool": "request_rates", "input": {
        "party_ids": list(parties), "material": "ms angle", "qty_hint": "2 tonne"}}], text="ask for rates")
    assert run.status == "waiting_approval", run.final_text
    return run, [a for a in s.list_approvals("pending") if a.run_id == run.id]


def decide(aid, approved=True):
    return client.post(f"/approvals/{aid}/decide", json={"approved": approved})


def link(aid):
    return client.post(f"/approvals/{aid}/whatsapp-link")


def mark_sent(aid):
    return client.post(f"/approvals/{aid}/manual-sent")


def run_of(s, run_id):
    return next(r for r in s.list_runs() if r.id == run_id)


def outside_sends():
    """Transport attempts to anyone but the owner, and any attempt that was not refused or skipped."""
    return [e for e in whatsapp.transport_log() if e["status"] not in ("failed", "skipped")
            or e["to"] != whatsapp.mask_phone(OWNER)]


def text_of(url):
    return parse_qs(urlsplit(url).query, keep_blank_values=True)["text"][0]


# ================================================================ the link for an approved quote
def test_an_approved_quote_gives_the_exact_click_to_chat_link(store):
    run, a = quote_run(store)
    r = decide(a.id)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "status": "approved",
                        "sent": {"manual": True, "delivery_status": "awaiting_manual_send"}}
    stored = store.get_approval(a.id)
    assert stored.delivery_status == DeliveryStatus.awaiting_manual_send and stored.delivery_message_id is None
    got = link(a.id)
    assert got.status_code == 200, got.text
    assert got.headers["cache-control"] == "no-store"
    body = got.json()
    assert set(body) == {"approval_id", "url", "recipient", "delivery_status"}
    assert body["delivery_status"] == "awaiting_manual_send"
    assert body["recipient"] == {"party_id": "b_auto", "name": "Pune Auto Components",
                                 "phone_masked": whatsapp.mask_phone(BUYER_CONTACT)}
    parts = urlsplit(body["url"])
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "wa.me", f"/{BUYER_CONTACT}")
    assert parts.path.strip("/") not in SEED_NUMBERS  # never the party book's made-up number
    assert text_of(body["url"]) == a.preview_text == stored.preview_text  # exact, never regenerated
    assert store.get_approval(a.id).delivery_status == DeliveryStatus.awaiting_manual_send  # a link is not a send
    assert outside_sends() == []


@pytest.mark.parametrize("text", [
    "Namaste Pune Auto Components ji. Quotation from Shree Ganesh Fabricators:\nsteel bracket x 500 pcs @ Rs "
    "126.73/pc (ex-works, GST extra).\nValid till 2026-12-07. Reply YES to confirm the order.",
    "a b\tc\r\nd & e=f+g # h ? i / j % k ; l , m ' n \" o",
    "₹ 1,234.50 — हिंदी में संदेश 😀   end",
    "  leading and trailing spaces  \n\n",
])
def test_the_url_encodes_every_character_and_decodes_to_the_exact_text(text):
    url = manual.click_to_chat_url(BUYER_CONTACT, text)
    query = urlsplit(url).query
    assert query.startswith("text=") and unquote(query[len("text="):]) == text and text_of(url) == text
    assert not any(c in query[len("text="):] for c in " \n\r\t&#+?=/\"'")  # all percent-encoded
    assert url.isascii()


def test_reopening_the_link_never_creates_an_approval_or_marks_it_sent(store):
    run, a = quote_run(store)
    decide(a.id)
    before = [x.id for x in store.list_approvals()]
    urls = {link(a.id).json()["url"] for _ in range(3)}
    assert len(urls) == 1 and [x.id for x in store.list_approvals()] == before
    assert store.get_approval(a.id).delivery_status == DeliveryStatus.awaiting_manual_send
    assert run_of(store, run.id).status == "done"


# ================================================================ no link before approval or after a refusal
def test_pending_and_rejected_approvals_release_no_link(store):
    run, a = quote_run(store)
    r = link(a.id)
    assert r.status_code == 409 and "not approved yet" in r.json()["detail"] and "url" not in r.text
    assert decide(a.id, approved=False).status_code == 200
    r = link(a.id)
    assert r.status_code == 409 and "rejected" in r.json()["detail"]
    assert link("appr_nope").status_code == 404
    assert mark_sent(a.id).status_code == 409


def test_a_quote_refused_at_approval_releases_no_link(store):
    run, a = quote_run(store, price="walk_away")
    assert client.put("/settings", json={"floor_pct": "0.18", "target_pct": "0.21"}).status_code == 200
    r = decide(a.id)
    assert r.status_code == 422 and "G5" in r.json()["detail"]
    stored = store.get_approval(a.id)
    assert stored.status == ApprovalStatus.rejected and stored.delivery_status == DeliveryStatus.refused
    assert link(a.id).status_code == 409 and outside_sends() == []


def test_a_stale_best_rate_is_still_refused_at_approval(store):
    store.add_rate(Rate(party_id="s_new", material="MS angle", rate_per_kg_ex_gst=D("70"), gst_pct=D("18"),
                        basis=Basis.delivered, quoted_on=ENQ_DAY, valid_until=ENQ_DAY, confirmed_by_owner=True))
    run, a = quote_run(store)
    r = decide(a.id)
    assert r.status_code == 422 and "G8" in r.json()["detail"] and link(a.id).status_code == 409


def test_an_unsupported_action_is_never_approved_in_manual_mode(store):
    store.add_approval(ApprovalRequest(id="appr_x", run_id="run_x", action="send_message", args={},
                                       preview_text="hello", to_party_id="b_auto", created_at=datetime.now()))
    r = decide("appr_x")
    assert r.status_code == 422 and store.get_approval("appr_x").delivery_status == DeliveryStatus.refused
    assert link("appr_x").status_code == 409


# ================================================================ re-checked every time a link is asked for
def _refused_on_link(store, a, run, says):
    r = link(a.id)
    assert r.status_code == 422 and says in r.json()["detail"] and "url" not in r.text
    stored = store.get_approval(a.id)
    assert stored.status == ApprovalStatus.approved and stored.delivery_status == DeliveryStatus.refused
    assert stored.preview_text == a.preview_text  # never rewritten
    again = link(a.id)
    assert again.status_code == 409 and "refused by a safety re-check" in again.json()["detail"]
    assert mark_sent(a.id).status_code == 409
    final = run_of(store, run.id)
    assert final.status == "blocked" and "refused by a safety re-check" in final.final_text
    assert "may already have been used" in final.final_text


def test_a_raised_floor_after_approval_refuses_the_link_for_good(store):
    run, a = quote_run(store, price="walk_away")
    assert decide(a.id).status_code == 200
    store.save_settings(store.settings().model_copy(update={"floor_pct": D("0.18"), "target_pct": D("0.21")}))
    _refused_on_link(store, a, run, "G5")
    store.save_settings(store.settings().model_copy(update={"floor_pct": D("0.15"), "target_pct": D("0.20")}))
    assert link(a.id).status_code == 409  # safe again does not bring the link back: draft and approve again


def test_an_expired_quote_releases_no_link(store, monkeypatch):
    run, a = quote_run(store)
    assert decide(a.id).status_code == 200
    monkeypatch.setattr(approvals, "_today", lambda: date(2026, 12, 9))  # valid till 2026-12-07
    monkeypatch.setattr(api.main, "_today", lambda: date(2026, 12, 9))
    _refused_on_link(store, a, run, "expired")


def test_a_rate_that_went_stale_after_approval_refuses_the_link(store, monkeypatch):
    store.add_rate(Rate(party_id="s_new", material="MS angle", rate_per_kg_ex_gst=D("70"), gst_pct=D("18"),
                        basis=Basis.delivered, quoted_on=ENQ_DAY, valid_until=DECIDE_DAY, confirmed_by_owner=True))
    run, a = quote_run(store)
    assert decide(a.id).status_code == 200  # fresh on the decision day
    monkeypatch.setattr(approvals, "_today", lambda: date(2026, 12, 6))
    monkeypatch.setattr(api.main, "_today", lambda: date(2026, 12, 6))
    _refused_on_link(store, a, run, "G8")


def test_a_changed_unit_name_refuses_a_rate_request_link(store, monkeypatch):
    run, (a, _) = rates_run(store)
    assert decide(a.id).status_code == 200
    monkeypatch.setenv("UNIT_NAME", "Another Unit")
    r = link(a.id)
    assert r.status_code == 422 and store.get_approval(a.id).delivery_status == DeliveryStatus.refused


# ================================================================ rate requests to suppliers
def test_rate_requests_get_links_to_each_registered_supplier(store):
    run, reqs = rates_run(store)
    assert {a.to_party_id for a in reqs} == {"s_sharma", "s_far"}
    for a in reqs:
        assert decide(a.id).status_code == 200
    for a in reqs:
        body = link(a.id).json()
        want = {"s_sharma": SHARMA_CONTACT, "s_far": FAR_CONTACT}[a.to_party_id]
        assert urlsplit(body["url"]).path == f"/{want}" and text_of(body["url"]) == a.preview_text
    assert run_of(store, run.id).status == "done" and outside_sends() == []


def test_an_unregistered_recipient_is_refused_and_the_approval_stays_pending(store):
    run, (a,) = rates_run(store, parties=("s_gupta",))  # a real party, made-up number, no registered contact
    r = decide(a.id)
    assert r.status_code == 422 and "No WhatsApp contact is registered for s_gupta" in r.json()["detail"]
    stored = store.get_approval(a.id)
    assert stored.status == ApprovalStatus.pending and stored.delivery_status is None
    assert "910000000003" not in r.text
    assert decide(a.id, approved=False).status_code == 200  # rejecting needs no contact


# ================================================================ owner-confirmed sending
def test_owner_confirmed_sending_is_the_owners_statement_not_delivery(store):
    run, a = quote_run(store)
    decide(a.id)
    r = mark_sent(a.id)
    assert r.status_code == 200 and r.json() == {"ok": True, "approval_id": a.id,
                                                 "delivery_status": "owner_confirmed_sent"}
    assert store.get_approval(a.id).delivery_status == DeliveryStatus.owner_confirmed_sent
    assert mark_sent(a.id).status_code == 409
    again = link(a.id)
    assert again.status_code == 409 and "already marked it as sent" in again.json()["detail"]
    (q,) = [x for x in client.get("/quotes").json() if x["id"] == a.id]
    assert q["status"] == "approved" and q["delivery_status"] == "owner_confirmed_sent"  # never "sent"
    final = run_of(store, run.id)
    assert final.status == "done" and "you marked it as sent on WhatsApp" in final.final_text
    assert "not verified" in final.final_text


def test_manual_delivery_records_survive_a_restart(store):
    run, a = quote_run(store)
    decide(a.id)
    mark_sent(a.id)
    if store.url:
        from api.store_sql import SqlStore
        peer = SqlStore(store.url, owner_phone=OWNER)
        try:
            assert peer.get_approval(a.id).delivery_status == DeliveryStatus.owner_confirmed_sent
        finally:
            peer.close()
    else:
        assert store.get_approval(a.id).delivery_status == DeliveryStatus.owner_confirmed_sent


@pytest.mark.parametrize("approval_status,current,target,ok", [
    ("approved", None, "awaiting_manual_send", True),
    ("rejected", None, "awaiting_manual_send", False),
    ("approved", "awaiting_manual_send", "awaiting_manual_send", False),
    ("approved", "awaiting_manual_send", "owner_confirmed_sent", True),
    ("approved", None, "owner_confirmed_sent", False),
    ("approved", "dry_run", "owner_confirmed_sent", False),
    ("approved", "awaiting_manual_send", "refused", True),
    ("approved", None, "refused", False),
    ("approved", "owner_confirmed_sent", "refused", False),
    ("approved", "refused", "owner_confirmed_sent", False),
    ("approved", "awaiting_manual_send", "accepted", False),
    ("approved", "sending", "dry_run", True),
    ("rejected", None, "refused", True),
])
def test_the_delivery_transition_rule(approval_status, current, target, ok):
    assert delivery_move_allowed(approval_status, current, target) is ok


def test_both_stores_move_manual_records_one_way(store):
    run, a = quote_run(store)
    decide(a.id)
    assert not store.record_delivery(a.id, DeliveryStatus.awaiting_manual_send)
    assert not store.record_delivery(a.id, DeliveryStatus.accepted)
    assert store.record_delivery(a.id, DeliveryStatus.owner_confirmed_sent)
    assert not store.record_delivery(a.id, DeliveryStatus.refused)
    assert store.get_approval(a.id).delivery_status == DeliveryStatus.owner_confirmed_sent


# ================================================================ concurrency
def _together(n, fn):
    barrier, out = threading.Barrier(n), [None] * n

    def go(i):
        barrier.wait()
        try:
            out[i] = fn(i)
        except HTTPException as e:
            out[i] = e.status_code
    ts = [threading.Thread(target=go, args=(i,)) for i in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    return out


def test_concurrent_approvals_decide_and_record_once(store):
    run, a = quote_run(store)
    out = _together(8, lambda i: approvals.decide(a.id, True, by=f"t{i}"))
    assert sum(isinstance(x, dict) for x in out) == 1 and out.count(409) == 7
    assert store.get_approval(a.id).delivery_status == DeliveryStatus.awaiting_manual_send


def test_concurrent_links_and_confirmations_never_link_after_the_confirmation(store):
    run, a = quote_run(store)
    decide(a.id)
    out = _together(10, lambda i: (manual.manual_sent(a.id) if i % 5 == 0
                                   else manual.whatsapp_link(a.id, type("R", (), {"headers": {}})())))
    confirms = [x for i, x in enumerate(out) if i % 5 == 0]
    assert sum(isinstance(x, dict) for x in confirms) == 1 and confirms.count(409) == 1
    assert all(isinstance(x, dict) or x == 409 for x in out)
    assert store.get_approval(a.id).delivery_status == DeliveryStatus.owner_confirmed_sent
    assert link(a.id).status_code == 409


def test_concurrent_refusal_and_confirmation_end_in_exactly_one_state(store):
    run, a = quote_run(store, price="walk_away")
    decide(a.id)
    store.save_settings(store.settings().model_copy(update={"floor_pct": D("0.18"), "target_pct": D("0.21")}))
    out = _together(6, lambda i: (manual.manual_sent(a.id) if i % 2
                                  else manual.whatsapp_link(a.id, type("R", (), {"headers": {}})())))
    final = store.get_approval(a.id).delivery_status
    assert final in (DeliveryStatus.refused, DeliveryStatus.owner_confirmed_sent)
    assert not any(isinstance(x, dict) and "url" in x for x in out)  # an unsafe quote never released a link
    if final == DeliveryStatus.refused:
        assert out.count(422) == 1 and all(x == 409 for i, x in enumerate(out) if i % 2)
    else:
        assert sum(isinstance(x, dict) for x in out) == 1


# ================================================================ never an automatic send
def test_manual_mode_never_calls_meta_even_with_dry_run_off(store, monkeypatch):
    monkeypatch.setenv("WHATSAPP_DRY_RUN", "0")
    monkeypatch.setenv("WHATSAPP_TOKEN", "placeholder-token-not-real")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "123456789012345")
    entry = whatsapp._send(BUYER_CONTACT, "text", "hello")  # the real send path refuses before any network use
    assert entry["status"] == "failed" and "manual outbound mode" in entry["reason"]
    with pytest.raises(whatsapp.OutboundError):
        whatsapp._result(whatsapp._send(BUYER_CONTACT, "buttons", "x", [("approve:a1", "Approve")]))
    run, a = quote_run(store)
    assert decide(a.id).status_code == 200 and link(a.id).status_code == 200
    assert all(e["status"] in ("failed", "skipped") for e in whatsapp.transport_log())


def test_simulated_and_webhook_buttons_cannot_send_in_manual_mode(store):
    run, a = quote_run(store)
    out = whatsapp.handle_button(OWNER, f"approve:{a.id}")
    assert out["status_code"] == 200 and out["sent"] == {"manual": True, "delivery_status": "awaiting_manual_send"}
    assert store.get_approval(a.id).delivery_status == DeliveryStatus.awaiting_manual_send
    run2, (b,) = rates_run(store, parties=("s_gupta",))
    with pytest.raises(HTTPException) as e:  # no registered contact: the same 422, still pending
        whatsapp.handle_button(OWNER, f"approve:{b.id}")
    assert e.value.status_code == 422 and store.get_approval(b.id).status == ApprovalStatus.pending
    assert outside_sends() == []


@pytest.mark.parametrize("route,method,body", [
    ("/simulate/message", "post", {"from_phone": "910000000001", "text": "MS angle 84"}),
    ("/simulate/button", "post", {"from_phone": OWNER, "button_id": "approve:appr_1"}),
    ("/simulate/outbox", "get", None),
])
def test_simulation_is_off_in_manual_mode(store, route, method, body):
    r = getattr(client, method)(route, **({"json": body} if body else {}))
    assert r.status_code == 404 and store.list_runs() == []


# ================================================================ owner notifications stay on the dashboard
@pytest.mark.parametrize("owner_phone", [OWNER, ""])
def test_owner_notifications_are_kept_on_the_dashboard(store, monkeypatch, owner_phone):
    monkeypatch.setenv("OWNER_PHONE", owner_phone)
    run_agent(store, EventKind.owner_message, [{"tool": "notify_owner", "input": {"text": "Sharma rate is in."}}],
              text="any news?")
    assert client.get("/owner/outbox").json()[-1] == "Sharma rate is in."
    log = whatsapp.transport_log()
    assert log and all(e["status"] == "skipped" and e["body"] is None for e in log)
    assert "dashboard" in log[0]["reason"]
    run, a = quote_run(store)  # the pending approval is on the dashboard, and approving needs no owner number
    assert [x.id for x in store.list_approvals("pending")] == [a.id]
    assert decide(a.id).status_code == 200


# ================================================================ honest wording through the lifecycle
def test_every_message_about_a_manual_approval_says_nothing_was_sent_by_the_app(store, monkeypatch):
    run, a = quote_run(store)
    events = []
    real = api.deps.process_event
    monkeypatch.setattr(api.deps, "process_event", lambda ev: (events.append(ev), real(ev))[1])
    decide(a.id)
    (ev,) = events
    assert ev.kind == EventKind.approval_decided and "the app sent nothing" in ev.text
    assert "not known whether they have" in ev.text and "accepted" not in ev.text
    final = run_of(store, run.id)
    assert final.status == "done" and "the app sent nothing: send it yourself on WhatsApp" in final.final_text
    for words in (final.final_text, ev.text):
        assert "WhatsApp accepted" not in words and "dry run" not in words.lower()


# ================================================================ configuration
@pytest.mark.parametrize("raw,says", [
    ("b_auto", "entry 1"), ("b_auto=+910000009021", "entry 1"), ("b_auto=12345", "entry 1"),
    ("b_auto=910000009021,", "entry 2"), ("b auto=910000009021", "entry 1"),
    ("b_auto=910000009021,b_auto=910000009022", "more than once"),
    ("b_auto=910000009021,s_sharma=910000009021", "same number"),
])
def test_malformed_contact_registers_are_refused_without_numbers(raw, says):
    with pytest.raises(manual.ContactsError) as e:
        manual.parse_contacts(raw)
    assert says in str(e.value) and "910000009021" not in str(e.value)


def test_contacts_must_be_real_recipients_in_the_party_book(store):
    parties = store.list_parties()
    for raw, says in [("b_none=910000009021", "not in the party book"),
                      (f"b_auto={OWNER}", "owner's own number")]:
        with pytest.raises(manual.ContactsError) as e:
            manual.check_contacts(manual.parse_contacts(raw), parties, OWNER)
        assert says in str(e.value) and OWNER not in str(e.value)
    assert manual.parse_contacts("") == {} and manual.parse_contacts(None) == {}


@pytest.mark.parametrize("seed_number", sorted(manual.seed_numbers()))
def test_every_seed_number_is_refused_even_against_another_party(store, seed_number):
    for party_id in ("b_auto", "s_sharma", "t_a"):  # its own party or any other one
        with pytest.raises(manual.ContactsError) as e:
            manual.check_contacts(manual.parse_contacts(f"{party_id}={seed_number}"), store.list_parties(), OWNER,
                                  manual.seed_numbers())
        assert "made-up demo number" in str(e.value) and seed_number not in str(e.value)


def test_seed_numbers_come_from_the_seed_and_valid_contacts_still_pass(store):
    from shared.models import PartyType
    assert manual.seed_numbers() == {p.phone for p in store.list_parties()
                                     if p.type != PartyType.owner and p.phone}
    manual.check_contacts(manual.parse_contacts(CONTACTS), store.list_parties(), OWNER, manual.seed_numbers())
    # the validator only refuses seed numbers when asked: a real party book (no fictional set) is not restricted
    manual.check_contacts(manual.parse_contacts("b_auto=910000000021"), store.list_parties(), OWNER)


def test_a_registered_seed_number_disables_links_at_runtime(store, monkeypatch):
    monkeypatch.setenv("MANUAL_WHATSAPP_CONTACTS", f"b_auto=910000000001,s_sharma={SHARMA_CONTACT}")
    run, a = quote_run(store)
    r = decide(a.id)
    assert r.status_code == 503 and "made-up demo number" in r.json()["detail"] and "910000000001" not in r.text
    assert store.get_approval(a.id).status == ApprovalStatus.pending and outside_sends() == []


@pytest.mark.parametrize("raw", ["b_auto=910000009021,s_sharma", "b_none=910000009021", f"b_auto={OWNER}"])
def test_a_misconfigured_register_disables_every_link_and_approval(store, monkeypatch, raw):
    monkeypatch.setenv("MANUAL_WHATSAPP_CONTACTS", raw)
    run, a = quote_run(store)
    r = decide(a.id)
    assert r.status_code == 503 and "misconfigured" in r.json()["detail"]
    assert OWNER not in r.text and "910000009021" not in r.text
    assert store.get_approval(a.id).status == ApprovalStatus.pending


def test_the_register_is_fixed_for_the_server_session(store, monkeypatch):
    run, a = quote_run(store)
    decide(a.id)
    monkeypatch.setenv("MANUAL_WHATSAPP_CONTACTS", "b_auto=910000009999")  # changed after start: not read again
    assert urlsplit(link(a.id).json()["url"]).path == f"/{BUYER_CONTACT}"


def test_a_new_session_never_redirects_an_earlier_approval(store, monkeypatch):
    run, a = quote_run(store)
    decide(a.id)
    manual._reset()  # a server restart
    monkeypatch.setenv("MANUAL_WHATSAPP_CONTACTS", "b_auto=910000009999")
    r = link(a.id)
    assert r.status_code == 409 and "draft and approve it again" in r.json()["detail"] and "url" not in r.text
    manual._reset()
    monkeypatch.setenv("MANUAL_WHATSAPP_CONTACTS", CONTACTS)  # even the same register: the binding is gone
    assert link(a.id).status_code == 409
    assert store.get_approval(a.id).delivery_status == DeliveryStatus.awaiting_manual_send  # honest: not refused


@pytest.mark.parametrize("value", ["bogus", "Manual", "manual ", "MANUAL", "meta"])
def test_an_invalid_outbound_mode_fails_closed(store, monkeypatch, value):
    monkeypatch.setenv("WHATSAPP_OUTBOUND_MODE", value)
    assert whatsapp.outbound_mode() == "invalid"
    run, a = quote_run(store)
    r = decide(a.id)
    assert r.status_code == 503 and store.get_approval(a.id).status == ApprovalStatus.pending
    assert decide(a.id, approved=False).status_code == 200  # rejecting sends nothing and still works
    assert link(a.id).status_code == 404 and mark_sent(a.id).status_code == 404
    assert client.post("/simulate/message", json={"from_phone": OWNER, "text": "x"}).status_code == 404
    assert whatsapp._send(BUYER_CONTACT, "text", "hi")["status"] == "failed"


def test_manual_routes_are_off_in_cloud_mode(store, monkeypatch):
    monkeypatch.setenv("WHATSAPP_OUTBOUND_MODE", "cloud")
    monkeypatch.setattr(whatsapp, "send_text", lambda to, body, **k: {"dry_run": True})
    run, a = quote_run(store)
    assert decide(a.id).json()["sent"] == {"dry_run": True}
    assert link(a.id).status_code == 404 and mark_sent(a.id).status_code == 404


# ================================================================ browsers: local dashboard only in manual mode
DASHBOARDS = ("http://127.0.0.1:3000", "http://localhost:3000")
BAD_ORIGINS = ("https://evil.example", "null", "http://127.0.0.1:3001", "http://localhost:3000.evil.example",
               "HTTP://LOCALHOST:3000", "http://127.0.0.1:3000/")
BAD_HOSTS = ("evil.example", "evil.example:8000", "127.0.0.1.evil.example:8000", "localhost.evil.example",
             "10.0.0.5:8000", "[::1]:8000", "")


def state(s, aid):
    a = s.get_approval(aid)
    return a.status, a.delivery_status


@pytest.mark.parametrize("origin", BAD_ORIGINS)
def test_an_unauthorised_origin_cannot_approve_link_or_mark_sent(store, origin):
    """Refused before any route runs: not just an unreadable answer, nothing changes."""
    run, a = quote_run(store)
    hdr = {"Origin": origin}
    r = client.post(f"/approvals/{a.id}/decide", json={"approved": True}, headers=hdr)
    assert r.status_code == 403 and "access-control-allow-origin" not in r.headers
    assert state(store, a.id) == (ApprovalStatus.pending, None)
    r = client.post(f"/approvals/{a.id}/decide", json={"approved": False}, headers=hdr)
    assert r.status_code == 403 and state(store, a.id) == (ApprovalStatus.pending, None)
    assert decide(a.id).status_code == 200  # now approved, from a local tool
    for route in ("whatsapp-link", "manual-sent"):
        r = client.post(f"/approvals/{a.id}/{route}", headers=hdr)
        assert r.status_code == 403 and "wa.me" not in r.text and BUYER_CONTACT not in r.text
        assert state(store, a.id) == (ApprovalStatus.approved, DeliveryStatus.awaiting_manual_send)
    assert run_of(store, run.id).status == "done" and outside_sends() == []


def test_a_refusal_on_link_cannot_be_triggered_from_another_site(store):
    run, a = quote_run(store, price="walk_away")
    decide(a.id)
    store.save_settings(store.settings().model_copy(update={"floor_pct": D("0.18"), "target_pct": D("0.21")}))
    r = client.post(f"/approvals/{a.id}/whatsapp-link", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert state(store, a.id) == (ApprovalStatus.approved, DeliveryStatus.awaiting_manual_send)


@pytest.mark.parametrize("host", BAD_HOSTS)
def test_a_foreign_host_is_refused_dns_rebinding(store, host):
    run, a = quote_run(store)
    for path, body in ((f"/approvals/{a.id}/decide", {"approved": True}), (f"/approvals/{a.id}/manual-sent", None)):
        r = client.post(path, json=body, headers={"Host": host})
        assert r.status_code == 403 and "127.0.0.1 or localhost" in r.json()["detail"]
    assert client.get("/approvals", headers={"Host": host}).status_code == 403  # every route, reads too
    assert state(store, a.id) == (ApprovalStatus.pending, None)


def test_header_values_are_never_echoed_in_a_refusal(store):
    r = client.get("/health", headers={"Origin": "https://evil.example/<x>", "Host": "attacker.example:1"})
    assert r.status_code == 403 and "evil" not in r.text and "attacker" not in r.text


@pytest.mark.parametrize("origin", DASHBOARDS)
@pytest.mark.parametrize("host", ["127.0.0.1:8000", "localhost:8000", "127.0.0.1:8001", "LOCALHOST:8000", "127.0.0.1"])
def test_the_local_dashboard_works_end_to_end(store, origin, host):
    run, a = quote_run(store)
    hdr = {"Origin": origin, "Host": host}
    pre = client.options(f"/approvals/{a.id}/whatsapp-link",
                         headers={**hdr, "Access-Control-Request-Method": "POST",
                                  "Access-Control-Request-Headers": "content-type"})
    assert pre.status_code == 200 and pre.headers["access-control-allow-origin"] == origin
    r = client.post(f"/approvals/{a.id}/decide", json={"approved": True}, headers=hdr)
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == origin
    r = client.post(f"/approvals/{a.id}/whatsapp-link", headers=hdr)
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == origin
    assert r.headers["cache-control"] == "no-store"
    assert client.post(f"/approvals/{a.id}/manual-sent", headers=hdr).status_code == 200
    assert state(store, a.id) == (ApprovalStatus.approved, DeliveryStatus.owner_confirmed_sent)


def test_a_local_cli_without_origin_works(store):
    run, a = quote_run(store)
    for base in ("http://127.0.0.1:8000", "http://localhost:8000"):
        assert TestClient(api.main.app, base_url=base).get("/health").status_code == 200
    assert decide(a.id).status_code == 200 and link(a.id).status_code == 200 and mark_sent(a.id).status_code == 200


def test_preflight_from_another_site_is_refused(store):
    pre = client.options("/approvals/appr_1/manual-sent",
                         headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
    assert pre.status_code == 403 and "access-control-allow-origin" not in pre.headers


def test_the_invalid_mode_has_the_same_boundary(store, monkeypatch):
    monkeypatch.setenv("WHATSAPP_OUTBOUND_MODE", "bogus")
    run, a = quote_run(store)
    r = client.post(f"/approvals/{a.id}/decide", json={"approved": False}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and state(store, a.id) == (ApprovalStatus.pending, None)


@pytest.mark.parametrize("host", ["testserver", "evil.example:8000"])
def test_cloud_mode_is_unchanged(store, monkeypatch, host):
    """Cloud (the --live / --offline demo): any origin and host, exactly as before."""
    monkeypatch.setenv("WHATSAPP_OUTBOUND_MODE", "cloud")
    monkeypatch.setattr(whatsapp, "send_text", lambda to, body, **k: {"dry_run": True})
    run, a = quote_run(store)
    r = client.post(f"/approvals/{a.id}/decide", json={"approved": True},
                    headers={"Origin": "https://evil.example", "Host": host})
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "*"
    pre = client.options("/health", headers={"Origin": "null", "Access-Control-Request-Method": "GET"})
    assert pre.headers.get("access-control-allow-origin") == "*"
