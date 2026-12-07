"""T2.2 outbound WhatsApp: send_text / send_buttons, transport log, owner notifications after a run. OWNER: Tarang.
Run: pytest -q api/tests/test_outbound.py

Offline only: live sends go to an httpx.MockTransport that records every request; the real network transport is
blocked for every test. The token is a placeholder. Env is scoped per test (monkeypatch).
Also: GET /simulate/outbox (A1) and approval send failures as HTTP 502 (A2). reject_rate: test_rate_decisions.py.
"""
import json
import logging
import threading
import traceback
from datetime import date, datetime
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

import api.deps
import api.main
from agent.llm import FakeLLM
from agent.store import InMemoryStore
from api import whatsapp
from shared.models import (AgentEvent, ApprovalRequest, ApprovalStatus, Basis, EventKind, FreightRate, Party,
                           PartyType, Rate)
import os as _os  # noqa: E402
from agent.templates import render as _render  # noqa: E402

# T3.4: a rate request exactly as request_rates renders it (approval-time checks refuse anything else)
RATE_REQUEST = _render("request_rates_no_qty", party_name="Sharma Steel", material="MS angle",
                       unit_name=_os.environ["UNIT_NAME"])

TOKEN = "placeholder-token-not-real"
PHONE_ID = "123456789012345"
OWNER = "910000000099"  # fake demo numbers
SUPPLIER = "910000000001"
URL = f"https://graph.facebook.com/v21.0/{PHONE_ID}/messages"
BODY = "Quotation: steel bracket x 500 pcs @ Rs 126.73/pc. Internal 119.27"
OK = {"messaging_product": "whatsapp", "contacts": [{"wa_id": SUPPLIER}], "messages": [{"id": "wamid.ABC123"}]}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("WHATSAPP_DRY_RUN", "1")
    monkeypatch.setenv("WHATSAPP_TOKEN", TOKEN)
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", PHONE_ID)
    monkeypatch.setenv("WHATSAPP_GRAPH_URL", "https://graph.facebook.com/v21.0")
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "")
    monkeypatch.setenv("USE_FAKE_LLM", "1")
    monkeypatch.setenv("STT_PROVIDER", "fake")
    monkeypatch.setenv("OWNER_PHONE", OWNER)

    def no_network(self, request):
        raise AssertionError(f"real network call attempted to {request.url.host}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    clear = getattr(whatsapp, "_clear_transport_log", None)
    if clear:
        clear()
    yield
    if clear:
        clear()


class FakeGraph:
    """Records every request. Queue items: httpx.Response, "timeout" (ReadTimeout), "connect" (ConnectError)."""

    def __init__(self, *responses):
        self.responses = list(responses or [httpx.Response(200, json=OK)])
        self.requests: list[httpx.Request] = []

    def __call__(self, req):
        self.requests.append(req)
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if item == "timeout":
            raise httpx.ReadTimeout("timed out", request=req)
        if item == "connect":
            raise httpx.ConnectError("refused", request=req)
        return item

    def client(self, **kw):
        return httpx.Client(transport=httpx.MockTransport(self), **kw)


def live(monkeypatch):
    monkeypatch.setenv("WHATSAPP_DRY_RUN", "0")


def last():
    return whatsapp.transport_log()[-1]


# ================================================================ send_text / send_buttons (live, mocked)
def test_send_text_live_payload_and_acceptance(monkeypatch):
    live(monkeypatch)
    g = FakeGraph()
    with g.client() as c:
        out = whatsapp.send_text(SUPPLIER, BODY, client=c)
    assert out == {"status": "sent", "message_id": "wamid.ABC123"}
    (req,) = g.requests
    assert req.method == "POST" and str(req.url) == URL
    assert req.headers["authorization"] == f"Bearer {TOKEN}" and req.headers["accept-encoding"] == "identity"
    assert json.loads(req.content) == {"messaging_product": "whatsapp", "recipient_type": "individual",
                                       "to": SUPPLIER, "type": "text", "text": {"body": BODY}}
    e = last()
    assert e["status"] == "sent" and e["message_id"] == "wamid.ABC123" and e["kind"] == "text"
    assert e["to"] == "******0001" and e.get("body") is None  # live bodies are never kept


def test_send_buttons_live_payload(monkeypatch):
    live(monkeypatch)
    g = FakeGraph()
    buttons = [("approve:appr_1", "Approve"), ("reject:appr_1", "Reject")]
    with g.client() as c:
        assert whatsapp.send_buttons(OWNER, "Approve this?", buttons, client=c) == \
            {"status": "sent", "message_id": "wamid.ABC123"}
    assert json.loads(g.requests[0].content) == {
        "messaging_product": "whatsapp", "recipient_type": "individual", "to": OWNER, "type": "interactive",
        "interactive": {"type": "button", "body": {"text": "Approve this?"}, "action": {"buttons": [
            {"type": "reply", "reply": {"id": "approve:appr_1", "title": "Approve"}},
            {"type": "reply", "reply": {"id": "reject:appr_1", "title": "Reject"}}]}}}
    assert last()["button_ids"] == ("approve:appr_1", "reject:appr_1")


# ================================================================ dry run
def test_send_text_dry_run_return_value_is_unchanged(capsys):
    assert whatsapp.send_text("919812345678", BODY) == {"dry_run": True}
    out = capsys.readouterr().out
    assert "******5678" in out and "not sent" in out and "126.73" not in out and "919812345678" not in out
    e = last()
    assert e["status"] == "dry_run" and e["body"] == BODY and e["to"] == "******5678" and e["kind"] == "text"


def test_send_buttons_dry_run_is_captured_not_sent(capsys):
    assert whatsapp.send_buttons(OWNER, "Rate to confirm", [("confirm_rate:rate_9", "Confirm")]) == {"dry_run": True}
    e = last()
    assert e["status"] == "dry_run" and e["kind"] == "buttons" and e["body"] == "Rate to confirm"
    assert e["button_ids"] == ("confirm_rate:rate_9",)
    assert "Rate to confirm" not in capsys.readouterr().out


@pytest.mark.parametrize("value", [None, "1", "", "true", "yes", "false", " 0"])
def test_anything_but_exactly_0_is_dry_run(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("WHATSAPP_DRY_RUN", raising=False)
    else:
        monkeypatch.setenv("WHATSAPP_DRY_RUN", value)
    assert whatsapp.send_text(SUPPLIER, "hello") == {"dry_run": True}  # the network is blocked: would fail


# ================================================================ payload and recipient validation
@pytest.mark.parametrize("buttons", [
    [],
    [("approve:a", "A"), ("reject:a", "B"), ("confirm_rate:r", "C"), ("approve:b", "D")],
    [("approve:a", "")],
    [("approve:a", "x" * 21)],
    [("approve:a", "One"), ("approve:a", "Two")],
    [("reject_rate:", "Wrong")],  # reject_rate is allowed (persistent rejection) but needs an id
    [("evil:x", "Go")],
    [("approve:", "Go")],
    [("approve:" + "a" * 250, "Go")],
    [("approve:a b", "Go")],
    [("approve:a", "Line\nbreak")],
    [(5, "Go")],
    [("approve:a",)],
])
def test_bad_buttons_are_refused_before_sending(monkeypatch, buttons):
    live(monkeypatch)
    g = FakeGraph()
    with g.client() as c, pytest.raises(whatsapp.OutboundError):
        whatsapp.send_buttons(OWNER, "body", buttons, client=c)
    assert g.requests == [] and last()["status"] == "failed"


@pytest.mark.parametrize("kind,body", [("text", ""), ("text", "x" * 4097), ("text", None), ("text", 5),
                                       ("buttons", ""), ("buttons", "x" * 1025)])
def test_bad_bodies_are_refused(kind, body):
    with pytest.raises(whatsapp.OutboundError):
        if kind == "text":
            whatsapp.send_text(SUPPLIER, body)
        else:
            whatsapp.send_buttons(OWNER, body, [("approve:a", "Approve")])
    e = last()
    assert e["status"] == "failed" and e.get("body") is None


def test_body_limits_are_inclusive():
    assert whatsapp.send_text(SUPPLIER, "x" * 4096) == {"dry_run": True}
    assert whatsapp.send_buttons(OWNER, "y" * 1024, [("approve:a", "Approve")]) == {"dry_run": True}


@pytest.mark.parametrize("to", ["", None, "+919800000000", "91 98000 00000", "abc", "1234567", "9" * 16, "../x"])
def test_bad_recipients_are_refused_even_in_dry_run(to):
    with pytest.raises(whatsapp.OutboundError):
        whatsapp.send_text(to, "hello")
    assert last()["status"] == "failed"


# ================================================================ live configuration (no credentials to untrusted places)
@pytest.mark.parametrize("graph", ["http://graph.facebook.com/v21.0", "https://evil.example/v21.0",
                                   "https://graph.facebook.com.evil.example/v21.0", "https://u:p@graph.facebook.com/v21.0",
                                   "https://graph.facebook.com:8443/v21.0", "https://graph.facebook.com/v21.0?x=1",
                                   "https://graph.facebook.com/evil", ""])
def test_untrusted_graph_endpoint_gets_no_request(monkeypatch, graph):
    live(monkeypatch)
    monkeypatch.setenv("WHATSAPP_GRAPH_URL", graph)
    g = FakeGraph()
    with g.client() as c, pytest.raises(whatsapp.OutboundError):
        whatsapp.send_text(SUPPLIER, "hello", client=c)
    assert g.requests == [] and last()["status"] == "failed"


@pytest.mark.parametrize("var,value", [("WHATSAPP_TOKEN", ""), ("WHATSAPP_PHONE_NUMBER_ID", ""),
                                       ("WHATSAPP_PHONE_NUMBER_ID", "12a"), ("WHATSAPP_PHONE_NUMBER_ID", "../me"),
                                       ("WHATSAPP_PHONE_NUMBER_ID", "1" * 33)])
def test_missing_or_bad_credentials_config_gets_no_request(monkeypatch, var, value):
    live(monkeypatch)
    monkeypatch.setenv(var, value)
    g = FakeGraph()
    with g.client() as c, pytest.raises(whatsapp.OutboundError):
        whatsapp.send_text(SUPPLIER, "hello", client=c)
    assert g.requests == []


# ================================================================ live outcomes: sent / failed / unknown, never retried
@pytest.mark.parametrize("response,status", [
    (httpx.Response(200, json={"messages": []}), "unknown"),
    (httpx.Response(200, json={"messages": [{"id": ""}]}), "unknown"),
    (httpx.Response(200, json={"messages": [{"id": 5}]}), "unknown"),
    (httpx.Response(200, content=b"not json"), "unknown"),
    (httpx.Response(200, content=b"[" * 100_000), "unknown"),
    (httpx.Response(200, content=iter([json.dumps(OK).encode()]), headers={"content-encoding": "gzip"}), "unknown"),
    (httpx.Response(400, json={"error": {"message": "bad"}}), "failed"),
    (httpx.Response(401), "failed"),
    (httpx.Response(429), "failed"),
    (httpx.Response(500), "unknown"),
    (httpx.Response(503), "unknown"),
    (httpx.Response(302, headers={"location": "https://evil.example/steal"}), "failed"),
    ("timeout", "unknown"),
    ("connect", "failed"),
])
def test_live_outcomes_are_classified_and_never_retried(monkeypatch, response, status):
    live(monkeypatch)
    g = FakeGraph(response)
    with g.client(follow_redirects=True) as c, pytest.raises(whatsapp.OutboundError):
        whatsapp.send_text(SUPPLIER, BODY, client=c)
    assert len(g.requests) == 1  # exactly one POST: no automatic retry, redirects not followed
    e = last()
    assert e["status"] == status and e["message_id"] is None


def test_timeout_is_uncertain_not_not_delivered(monkeypatch):
    live(monkeypatch)
    with FakeGraph("timeout").client() as c, pytest.raises(whatsapp.OutboundError) as err:
        whatsapp.send_text(SUPPLIER, BODY, client=c)
    e = last()
    assert e["status"] == "unknown" and "may" in e["reason"] and "may" in str(err.value)
    assert "not sent" not in str(err.value).lower()


def test_errors_and_logs_never_show_token_body_or_full_phone(monkeypatch, caplog):
    live(monkeypatch)
    caplog.set_level(logging.DEBUG)
    for response in ["timeout", httpx.Response(400, text=f"bad {TOKEN} {BODY} {SUPPLIER}"),
                     httpx.Response(200, text=f"{TOKEN} {BODY}")]:
        with FakeGraph(response).client() as c, pytest.raises(whatsapp.OutboundError) as err:
            whatsapp.send_text(SUPPLIER, BODY, client=c)
        text = "".join(traceback.format_exception(err.value)) + repr(err.value) + json.dumps(whatsapp.transport_log())
        for secret in (TOKEN, "126.73", SUPPLIER):
            assert secret not in text, secret
        assert err.value.__cause__ is None and err.value.__context__ is None
    for secret in (TOKEN, "126.73", SUPPLIER):
        assert secret not in caplog.text, secret


# ================================================================ transport log
def test_transport_log_is_bounded_to_200():
    for i in range(250):
        whatsapp.send_text(SUPPLIER, f"m{i}")
    log = whatsapp.transport_log()
    assert len(log) == 200 and log[0]["body"] == "m50" and log[-1]["body"] == "m249"


def test_transport_log_is_safe_under_concurrent_sends():
    errors = []

    def worker(n):
        try:
            for i in range(100):
                whatsapp.send_text(SUPPLIER, f"t{n}-{i}")
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    log = whatsapp.transport_log()
    assert errors == [] and len(log) == 200 and len({e["seq"] for e in log}) == 200


def test_transport_log_accessor_returns_copies():
    whatsapp.send_text(SUPPLIER, "original")
    log = whatsapp.transport_log()
    log[0]["body"] = "changed"
    log.clear()
    assert whatsapp.transport_log()[0]["body"] == "original"


# ================================================================ owner notifications after a run
def store_with(**kw) -> InMemoryStore:
    s = api.deps._seeded_store()
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def staged(s, party_id="s_sharma", rate="84.20", **kw) -> Rate:
    fields = dict(party_id=party_id, material="MS angle", rate_per_kg_ex_gst=Decimal(rate), gst_pct=Decimal("18"),
                  basis=Basis.delivered, quoted_on=date(2026, 12, 6), valid_until=date(2026, 12, 12)) | kw
    r = Rate(**fields)
    s.add_rate(r)
    return r


def approval(s, preview=None, status=None, qty_hint=None):
    """T3.4: a real fixed-template rate request (decision-time checks refuse anything else). qty_hint puts a
    recognisable number in the body (e.g. "126.73 kg") for the never-logged checks."""
    text = preview or (_render("request_rates", party_name="Sharma Steel", material="MS angle", qty_hint=qty_hint,
                               unit_name=_os.environ["UNIT_NAME"]) if qty_hint else RATE_REQUEST)
    a = ApprovalRequest(id=s.new_id("appr"), run_id="run_x", action="request_rates",
                        args={"material": "MS angle", "qty_hint": qty_hint},
                        preview_text=text, to_party_id="s_sharma",
                        created_at=datetime(2026, 12, 6, 10),
                        status=status or ApprovalStatus.pending)  # stored as given: add_approval is insert-only
    s.add_approval(a)
    return a


def notify(s, texts=(), rates=(), approvals=()):
    return whatsapp.deliver_run_notifications(s, list(texts), list(rates), list(approvals))


def test_owner_messages_are_delivered_in_order():
    s = api.deps._seeded_store()
    out = notify(s, texts=["first", "second"])
    assert [(e["kind"], e["body"], e["status"]) for e in out] == [("text", "first", "dry_run"),
                                                                   ("text", "second", "dry_run")]
    assert all(e["to"] == "******0099" for e in out)


def test_each_staged_rate_gets_its_own_unambiguous_read_back():
    s = api.deps._seeded_store()
    r1 = staged(s, "s_sharma", "84.20")
    r2 = staged(s, "s_jindal", "82.50", basis=Basis.ex_works, gst_pct=None, loading_per_kg=Decimal("0.35"),
                terms_days=30, validity_assumed=True)
    out = notify(s, rates=[r1, r2])
    assert len(out) == 2
    one, two = out
    assert one["button_ids"] == (f"confirm_rate:{r1.id}", f"reject_rate:{r1.id}")
    assert two["button_ids"] == (f"confirm_rate:{r2.id}", f"reject_rate:{r2.id}")
    assert r1.id in one["body"] and "Sharma Steel" in one["body"] and "MS angle" in one["body"]
    assert "Rs 84.20 per kg" in one["body"] and "18%" in one["body"] and "delivered" in one["body"]
    assert "12 Dec 2026" in one["body"] and "82.50" not in one["body"] and r2.id not in one["body"]
    assert r2.id in two["body"] and "Jindal" in two["body"] and "Rs 82.50 per kg" in two["body"]
    assert "GST rate: not given" in two["body"] and "ex-works" in two["body"] and "freight: not given" in two["body"]
    assert "Rs 0.35 per kg" in two["body"] and "30 days" in two["body"] and "assumed" in two["body"]
    assert "84.20" not in two["body"]


def test_read_back_has_a_wrong_button_for_that_rate():
    s = api.deps._seeded_store()
    r = staged(s)
    (e,) = notify(s, rates=[r])
    assert e["button_ids"] == (f"confirm_rate:{r.id}", f"reject_rate:{r.id}")
    assert "tap Wrong" in e["body"]


def test_read_back_shows_freight_given_on_an_ex_works_rate():
    s = api.deps._seeded_store()
    (e,) = notify(s, rates=[staged(s, basis=Basis.ex_works, freight_per_kg=Decimal("3.10"))])
    assert "freight Rs 3.10 per kg" in e["body"]


def test_freight_rate_read_back():
    s = api.deps._seeded_store()
    f = FreightRate(party_id="t_a", route_from="Mandi", route_to="Unit", trip_rate=Decimal("1500"),
                    capacity_kg=Decimal("1000"), quoted_on=date(2026, 12, 6), valid_until=date(2026, 12, 9))
    s.add_rate(f)
    (e,) = notify(s, rates=[f])
    assert e["button_ids"] == (f"confirm_rate:{f.id}", f"reject_rate:{f.id}")
    assert f.id in e["body"] and "Mandi" in e["body"] and "Unit" in e["body"] and "Rs 1500 per trip" in e["body"]
    assert "1000 kg" in e["body"]


def test_rate_already_confirmed_is_not_read_back():
    s = api.deps._seeded_store()
    r = staged(s)
    r.confirmed_by_owner = True
    assert notify(s, rates=[r]) == []


def test_rate_no_longer_in_the_store_is_not_read_back():
    s = api.deps._seeded_store()
    r = staged(s)
    s.rates.remove(r)
    assert notify(s, rates=[r]) == []


def test_pending_approval_gets_its_exact_preview_and_buttons():
    s = api.deps._seeded_store()
    a = approval(s)
    (e,) = notify(s, approvals=[a])
    assert e["button_ids"] == (f"approve:{a.id}", f"reject:{a.id}")
    assert a.preview_text in e["body"] and a.id in e["body"] and "Sharma Steel" in e["body"]
    assert SUPPLIER not in e["body"]


def test_decided_approvals_are_not_notified():
    s = api.deps._seeded_store()
    done = [approval(s, status=st) for st in (ApprovalStatus.approved, ApprovalStatus.rejected, ApprovalStatus.expired)]
    assert notify(s, approvals=done) == []


def test_approval_decided_in_the_store_since_capture_is_not_notified():
    s = api.deps._seeded_store()
    a = approval(s)
    stored = s.approvals[a.id].model_copy(update={"status": ApprovalStatus.approved})
    s.approvals[a.id] = stored  # the store's record is the source of truth
    assert notify(s, approvals=[a]) == []


def test_oversized_preview_is_never_approvable_from_a_partial_message():
    s = api.deps._seeded_store()
    a = approval(s, preview="Namaste ji. " + "Rate details line. " * 80 + "FINAL TERM: Rs 999/pc")
    (e,) = notify(s, approvals=[a])
    assert e["kind"] == "text" and e["button_ids"] == ()
    assert "dashboard" in e["body"] and a.id in e["body"]
    assert "Rate details line" not in e["body"] and "FINAL TERM" not in e["body"]
    assert not any(b.startswith("approve:") for x in whatsapp.transport_log() for b in x["button_ids"])


def test_no_owner_phone_means_skipped_and_nothing_sent():
    s = api.deps._seeded_store()
    s._settings = s.settings().model_copy(update={"owner_phone": ""})
    out = notify(s, texts=["hi"], rates=[staged(s)], approvals=[approval(s)])
    assert [e["status"] for e in out] == ["skipped"] * 3 and all(e.get("body") is None for e in out)


def test_one_failed_notification_does_not_stop_the_others_or_change_state(monkeypatch):
    s = api.deps._seeded_store()
    r, a = staged(s), approval(s)
    s.outbox_owner("hi", "run_x")
    before = (list(s.owner_outbox), r.confirmed_by_owner, a.status, len(s.rates), len(s.approvals))
    real, calls = whatsapp._send, []

    def flaky(*args, **kw):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return real(*args, **kw)

    monkeypatch.setattr(whatsapp, "_send", flaky)
    out = notify(s, texts=["hi"], rates=[r], approvals=[a])
    assert [e["status"] for e in out] == ["failed", "dry_run", "dry_run"]
    assert (list(s.owner_outbox), r.confirmed_by_owner, a.status, len(s.rates), len(s.approvals)) == before


# ================================================================ review fixes: stored data, wording, outcomes
def test_read_back_gst_wording_states_only_what_the_model_knows():
    s = api.deps._seeded_store()
    (e,) = notify(s, rates=[staged(s, gst_pct=Decimal("18"))])
    assert "Rs 84.20 per kg before GST" in e["body"] and "GST: 18% on top of this price" in e["body"]
    assert "claimable" not in e["body"].lower() and "ex GST" not in e["body"]


@pytest.mark.parametrize("firm,text", [(True, "Firm: yes (written, with a validity date)"),
                                       (False, "Firm: no (not a written quote with a validity date)")])
def test_read_back_firmness_wording_matches_normalise(firm, text):
    s = api.deps._seeded_store()
    (e,) = notify(s, rates=[staged(s, is_firm=firm)])
    assert text in e["body"] and "Not firm" not in e["body"]


def test_read_back_uses_the_stored_rate_not_the_captured_copy():
    s = api.deps._seeded_store()
    r = staged(s, rate="84.20")
    s.rates[s.rates.index(r)] = r.model_copy(update={"rate_per_kg_ex_gst": Decimal("85.10")})
    (e,) = notify(s, rates=[r])
    assert "Rs 85.10 per kg" in e["body"] and "84.20" not in e["body"]


def _freight(s, **kw):
    f = FreightRate(party_id="t_a", route_from="Mandi", route_to="Unit", trip_rate=Decimal("1500"),
                    capacity_kg=Decimal("1000"), quoted_on=date(2026, 12, 6), valid_until=date(2026, 12, 9), **kw)
    s.add_rate(f)
    return f


def test_removed_freight_rate_is_not_read_back():
    s = api.deps._seeded_store()
    f = _freight(s)
    s.freight.remove(f)
    assert notify(s, rates=[f]) == []


def test_confirmed_freight_rate_is_not_read_back():
    s = api.deps._seeded_store()
    f = _freight(s)
    f.confirmed_by_owner = True
    assert notify(s, rates=[f]) == []


class ProtocolOnly:
    """A store exposing only what the AgentStore protocol promises (like a future SqlStore): no `freight` list."""

    def __init__(self, s):
        self._s = s

    def __getattr__(self, name):
        if name in ("freight", "approvals", "rates"):
            raise AttributeError(name)
        return getattr(self._s, name)


def test_protocol_only_store_reads_back_material_and_freight_through_get_rate():
    s = api.deps._seeded_store()
    f, r = _freight(s), staged(s)
    out = notify(ProtocolOnly(s), rates=[f, r])
    assert [e["button_ids"][0] for e in out] == [f"confirm_rate:{f.id}", f"confirm_rate:{r.id}"]
    s.freight.remove(f)  # gone from the store: get_rate finds nothing, no read-back
    assert [e["button_ids"][0] for e in notify(ProtocolOnly(s), rates=[f, r])] == [f"confirm_rate:{r.id}"]


def test_approval_notification_uses_the_stored_record_throughout():
    s = api.deps._seeded_store()
    a = approval(s)
    s.approvals[a.id] = a.model_copy(update={"preview_text": "Namaste Gupta Metals ji. Stored text.",
                                             "to_party_id": "s_gupta"})
    (e,) = notify(s, approvals=[a])
    assert "Stored text." in e["body"] and "Gupta Metals" in e["body"]
    assert a.preview_text not in e["body"] and "Sharma Steel" not in e["body"]
    assert e["button_ids"] == (f"approve:{a.id}", f"reject:{a.id}")


def test_approval_missing_from_the_store_is_skipped():
    s = api.deps._seeded_store()
    a = approval(s)
    del s.approvals[a.id]
    assert notify(s, approvals=[a]) == []


def test_build_failure_is_failed_and_nothing_is_sent(monkeypatch):
    live(monkeypatch)
    g = FakeGraph()
    with g.client() as c, pytest.raises(whatsapp.OutboundError) as err:
        whatsapp.send_text(SUPPLIER, "bad \udcff text", client=c)
    assert g.requests == [] and last()["status"] == "failed" and "not sent" in str(err.value)


class Boom(Exception):
    pass


@pytest.mark.parametrize("where", ["transport", "body_read"])
def test_unexpected_error_after_sending_starts_is_unknown(monkeypatch, caplog, where):
    live(monkeypatch)
    caplog.set_level(logging.DEBUG)

    def explode():
        yield b'{"messages": ['
        raise Boom(f"read {BODY} {TOKEN}")

    def handler(req):
        handler.calls += 1
        if where == "transport":
            raise Boom(f"transport {BODY} {TOKEN} {SUPPLIER}")
        return httpx.Response(200, content=explode())

    handler.calls = 0
    with httpx.Client(transport=httpx.MockTransport(handler)) as c, pytest.raises(whatsapp.OutboundError) as err:
        whatsapp.send_text(SUPPLIER, BODY, client=c)
    assert handler.calls == 1
    e = last()
    assert e["status"] == "unknown" and "may or may not" in e["reason"]
    text = "".join(traceback.format_exception(err.value)) + json.dumps(whatsapp.transport_log()) + caplog.text
    for secret in (TOKEN, "126.73", SUPPLIER, "Boom"):
        assert secret not in text, secret
    assert err.value.__cause__ is None and err.value.__context__ is None


class _CloseFails(httpx.SyncByteStream):
    def __init__(self, data):
        self.data = data

    def __iter__(self):
        yield self.data

    def close(self):
        raise RuntimeError("close failed")


def test_response_cleanup_failure_does_not_change_an_accepted_send(monkeypatch):
    live(monkeypatch)
    g = FakeGraph(httpx.Response(200, stream=_CloseFails(json.dumps(OK).encode())))
    with g.client() as c:
        assert whatsapp.send_text(SUPPLIER, BODY, client=c) == {"status": "sent", "message_id": "wamid.ABC123"}
    assert last()["status"] == "sent"


def test_client_cleanup_failure_does_not_change_the_outcome(monkeypatch):
    live(monkeypatch)
    g = FakeGraph()
    real_client = httpx.Client

    class ClosingFails(real_client):
        def __init__(self, **kw):
            super().__init__(transport=httpx.MockTransport(g), **kw)

        def close(self):
            super().close()
            raise RuntimeError("close failed")

    monkeypatch.setattr(httpx, "Client", ClosingFails)
    assert whatsapp.send_text(SUPPLIER, BODY) == {"status": "sent", "message_id": "wamid.ABC123"}
    assert last()["status"] == "sent" and len(g.requests) == 1


def test_owner_notification_after_an_unexpected_send_error_is_unknown_not_failed(monkeypatch):
    live(monkeypatch)
    s = api.deps._seeded_store()
    real_client = httpx.Client

    def handler(req):
        raise Boom("after send")

    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    (e,) = notify(s, texts=["hello owner"])
    assert e["status"] == "unknown" and e.get("body") is None


# ================================================================ per-run recording store (api.deps)
def test_recording_store_delegates_and_records_successful_operations_only():
    s = api.deps._seeded_store()
    rec = api.deps.RunRecordingStore(s)
    rec.outbox_owner("hello", "run_1")
    r_staged = staged(rec)  # add_rate through the wrapper
    r_conf = Rate(party_id="s_far", material="MS angle", rate_per_kg_ex_gst=Decimal("80"), basis=Basis.delivered,
                  quoted_on=date(2026, 12, 6), valid_until=date(2026, 12, 12), confirmed_by_owner=True)
    rec.add_rate(r_conf)
    a = approval(rec)
    assert s.owner_outbox[-1] == "hello" and r_staged in s.rates and s.get_approval(a.id) == a  # one source of truth
    assert rec.owner_texts == ["hello"] and rec.staged_rates == [r_staged] and rec.new_approvals == [a]
    assert rec.get_party("s_sharma").name == "Sharma Steel" and rec.parties is s.parties  # everything else passes through


def test_recording_store_does_not_record_failed_operations():
    class Broken(InMemoryStore):
        def add_approval(self, a):
            raise RuntimeError("db down")

        def outbox_owner(self, text, run_id):
            raise RuntimeError("db down")

    rec = api.deps.RunRecordingStore(Broken())
    with pytest.raises(RuntimeError):
        rec.outbox_owner("x", "run_1")
    with pytest.raises(RuntimeError):
        approval(rec)
    assert rec.owner_texts == [] and rec.new_approvals == []


def _owner_event(text="check rates"):
    return AgentEvent(id="ev_t", kind=EventKind.owner_message, text=text, created_at=datetime(2026, 12, 6, 10))


@pytest.fixture
def app_store(monkeypatch):
    s = api.deps._seeded_store()
    monkeypatch.setattr(api.deps, "get_store", lambda: s)
    monkeypatch.setattr(api.main, "get_store", lambda: s)
    return s


def script(monkeypatch, *turns_per_run):
    """Each process_event gets a fresh FakeLLM with the next script."""
    scripts = [list(t) for t in turns_per_run]
    monkeypatch.setattr(api.deps, "get_llm", lambda: FakeLLM(scripts.pop(0) if scripts else []))


def test_process_event_delivers_owner_messages_and_new_approvals(monkeypatch, app_store):
    script(monkeypatch, [{"tool": "notify_owner", "input": {"text": "Asking Sharma Steel for a fresh rate."}},
                         {"tool": "request_rates", "input": {"party_ids": ["s_sharma"], "material": "MS angle"}}])
    run = api.deps.process_event(_owner_event())
    assert run.status == "waiting_approval"
    (appr,) = app_store.approvals.values()
    log = whatsapp.transport_log()
    assert [(e["kind"], e["status"]) for e in log] == [("text", "dry_run"), ("buttons", "dry_run")]
    assert log[0]["body"] == "Asking Sharma Steel for a fresh rate."
    assert log[1]["button_ids"] == (f"approve:{appr.id}", f"reject:{appr.id}") and appr.preview_text in log[1]["body"]
    assert app_store.owner_outbox == ["Asking Sharma Steel for a fresh rate."]  # owner outbox unchanged in shape


def test_each_run_only_notifies_its_own_items(monkeypatch, app_store):
    script(monkeypatch,
           [{"tool": "request_rates", "input": {"party_ids": ["s_sharma"], "material": "MS angle"}}],
           [{"tool": "notify_owner", "input": {"text": "Second run note."}}])
    api.deps.process_event(_owner_event("first"))
    first = len(whatsapp.transport_log())
    api.deps.process_event(_owner_event("second"))
    second = whatsapp.transport_log()[first:]
    assert [e["body"] for e in second] == ["Second run note."]  # the first run's approval is not sent again


def test_a_delivery_crash_never_breaks_the_run_or_its_records(monkeypatch, app_store):
    script(monkeypatch, [{"tool": "request_rates", "input": {"party_ids": ["s_sharma"], "material": "MS angle"}}])

    def boom(*a, **k):
        raise RuntimeError("delivery exploded")

    monkeypatch.setattr(whatsapp, "deliver_run_notifications", boom)
    run = api.deps.process_event(_owner_event())
    assert run.status == "waiting_approval" and len(app_store.approvals) == 1
    assert all(a.status == ApprovalStatus.pending for a in app_store.approvals.values())


def test_simulated_message_goes_through_delivery(monkeypatch, app_store):
    script(monkeypatch, [{"tool": "notify_owner", "input": {"text": "Got a voice note from Sharma Steel."}}])
    r = TestClient(api.main.app).post("/simulate/message", json={"from_phone": SUPPLIER, "media_id": "demo_voice_sharma"})
    assert r.status_code == 200
    assert [e["body"] for e in whatsapp.transport_log()] == ["Got a voice note from Sharma Steel."]
    assert TestClient(api.main.app).get("/owner/outbox").json() == ["Got a voice note from Sharma Steel."]


def test_approving_on_the_dashboard_is_unchanged(monkeypatch, app_store):
    a = approval(app_store)
    res = TestClient(api.main.app).post(f"/approvals/{a.id}/decide", json={"approved": True})
    assert res.json() == {"ok": True, "status": "approved", "sent": {"dry_run": True}}
    sent = [e for e in whatsapp.transport_log() if e["to"] == "******0001"]
    assert len(sent) == 1 and sent[0]["body"] == a.preview_text


def test_leak_check_still_blocks_before_any_send(monkeypatch, app_store):
    a = approval(app_store, preview="Our margin is fine, rate 84")
    res = TestClient(api.main.app).post(f"/approvals/{a.id}/decide", json={"approved": True})
    assert res.status_code == 422 and whatsapp.transport_log() == []


# ================================================================ buttons (owner only; reject_rate pending)
def test_owner_confirm_button_still_confirms(app_store):
    r = staged(app_store)
    whatsapp.handle_button(OWNER, f"confirm_rate:{r.id}")
    assert r.confirmed_by_owner is True


def test_non_owner_cannot_confirm(app_store):
    r = staged(app_store)
    whatsapp.handle_button(SUPPLIER, f"confirm_rate:{r.id}")
    assert r.confirmed_by_owner is False


def test_owner_wrong_button_rejects_and_keeps_the_rate(monkeypatch, app_store):
    monkeypatch.setattr(api.deps, "process_event", lambda ev: None)
    r = staged(app_store)
    whatsapp.handle_button(OWNER, f"reject_rate:{r.id}")
    assert r.rejected_by_owner is True and r.confirmed_by_owner is False and r in app_store.rates


# ================================================================ A1: GET /simulate/outbox (simulation + dry run only)
api_client = TestClient(api.main.app)


def sim(monkeypatch, simulate="1", dry="1"):
    for name, value in (("SIMULATE_ENABLED", simulate), ("WHATSAPP_DRY_RUN", dry)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


def sim_outbox():
    return api_client.get("/simulate/outbox")


SIM_KEYS = {"seq", "at", "to", "kind", "body", "buttons"}


def test_simulate_outbox_starts_empty(monkeypatch):
    sim(monkeypatch)
    r = sim_outbox()
    assert r.status_code == 200 and r.json() == []


@pytest.mark.parametrize("dry", ["1", None, "", "true"])  # the adapter's rule: anything but exactly "0" is dry run
def test_simulate_outbox_follows_the_adapters_dry_run_rule(monkeypatch, dry):
    sim(monkeypatch, dry=dry)
    whatsapp.send_text(SUPPLIER, BODY)
    assert sim_outbox().status_code == 200 and sim_outbox().json()[0]["body"] == BODY


@pytest.mark.parametrize("simulate,dry", [("0", "1"), (None, "1"), ("true", "1"), ("", "1"),  # simulation off
                                          ("1", "0"),                                        # live mode
                                          ("0", "0"), (None, "0")])                          # both off
def test_simulate_outbox_is_404_unless_both_modes_are_on(monkeypatch, simulate, dry):
    sim(monkeypatch)
    whatsapp.send_text(SUPPLIER, BODY)  # something to leak if the guard were missing
    sim(monkeypatch, simulate, dry)
    r = sim_outbox()
    assert r.status_code == 404 and BODY not in r.text and "0001" not in r.text


def test_simulate_outbox_shows_text_and_buttons_with_ids_matched_to_titles(monkeypatch):
    sim(monkeypatch)
    whatsapp.send_text(SUPPLIER, BODY)
    whatsapp.send_buttons(OWNER, "Approve this?", [("approve:appr_1", "Approve"), ("reject:appr_1", "Reject")])
    text, buttons = sim_outbox().json()
    assert set(text) == SIM_KEYS and set(buttons) == SIM_KEYS
    assert (text["kind"], text["body"], text["to"], text["buttons"]) == ("text", BODY, "******0001", [])
    assert (buttons["kind"], buttons["body"], buttons["to"]) == ("buttons", "Approve this?", "******0099")
    assert buttons["buttons"] == [{"id": "approve:appr_1", "title": "Approve"}, {"id": "reject:appr_1", "title": "Reject"}]
    assert text["seq"] < buttons["seq"] and datetime.fromisoformat(text["at"])


def test_simulate_outbox_excludes_live_records(monkeypatch):
    sim(monkeypatch, dry="0")
    g = FakeGraph(httpx.Response(200, json=OK), httpx.Response(400, json={"error": {}}), "timeout")
    with g.client() as c:
        whatsapp.send_text(SUPPLIER, "LIVE sent", client=c)
        with pytest.raises(whatsapp.OutboundError):
            whatsapp.send_text(SUPPLIER, "LIVE failed", client=c)
        with pytest.raises(whatsapp.OutboundError):
            whatsapp.send_buttons(OWNER, "LIVE unknown", [("approve:a", "Approve")], client=c)
    assert len(g.requests) == 3 and sim_outbox().status_code == 404  # live mode: no endpoint at all
    sim(monkeypatch)
    with pytest.raises(whatsapp.OutboundError):
        whatsapp.send_text("12", "INVALID recipient")  # failed validation in dry run: not a simulated send
    whatsapp.send_text(SUPPLIER, "simulated")
    out = sim_outbox()
    assert [e["body"] for e in out.json()] == ["simulated"]
    assert "LIVE" not in out.text and "INVALID" not in out.text and "wamid" not in out.text
    assert all(e.get("buttons") is None for e in whatsapp.transport_log() if e["status"] != "dry_run")


def test_simulate_outbox_keeps_at_most_200(monkeypatch):
    sim(monkeypatch)
    for i in range(205):
        whatsapp.send_text(SUPPLIER, f"m{i}")
    out = sim_outbox().json()
    assert len(out) == 200 and out[0]["body"] == "m5" and out[-1]["body"] == "m204"


def test_simulate_outbox_masks_recipients_and_holds_no_credentials(monkeypatch):
    sim(monkeypatch)
    whatsapp.send_text("919812345678", "hello")
    whatsapp.send_buttons(OWNER, "rate?", [("confirm_rate:rate_9", "Confirm")])
    r = sim_outbox()
    assert [e["to"] for e in r.json()] == ["******5678", "******0099"]
    for secret in ("919812345678", OWNER, TOKEN, PHONE_ID):
        assert secret not in r.text


def test_simulate_outbox_is_a_snapshot(monkeypatch):
    sim(monkeypatch)
    whatsapp.send_buttons(OWNER, "rate?", [("confirm_rate:rate_9", "Confirm")])
    first = whatsapp.simulated_outbox()
    first[0]["body"] = "changed"
    first[0]["buttons"].append({"id": "x", "title": "y"})
    first.clear()
    again = whatsapp.simulated_outbox()
    assert again[0]["body"] == "rate?" and again[0]["buttons"] == [{"id": "confirm_rate:rate_9", "title": "Confirm"}]
    assert sim_outbox().json() == again and last()["body"] == "rate?"


def test_owner_outbox_route_is_unchanged(monkeypatch, app_store):
    sim(monkeypatch)
    app_store.outbox_owner("hello owner", "run_x")
    whatsapp.send_text(SUPPLIER, BODY)  # a simulated send never appears in /owner/outbox
    r = api_client.get("/owner/outbox")
    assert r.status_code == 200 and r.json() == ["hello owner"]


# ================================================================ A2: approval send failures (HTTP 502, no resend)
@pytest.fixture
def events(monkeypatch):
    got = []
    monkeypatch.setattr(api.deps, "process_event", got.append)
    return got


def live_graph(monkeypatch, *responses):
    """Live mode where every internally created httpx.Client goes to a FakeGraph."""
    live(monkeypatch)
    g, real = FakeGraph(*responses), httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(g), **kw))
    return g


def decide(aid, approved=True, note=None):
    return api_client.post(f"/approvals/{aid}/decide", json={"approved": approved, "note": note})


def to_supplier(g):
    return [q for q in g.requests if json.loads(q.content)["to"] == SUPPLIER]


def test_dry_run_approval_is_unchanged_and_the_event_says_nothing_was_sent(app_store, events):
    a = approval(app_store)
    r = decide(a.id, note="ok")
    assert r.status_code == 200 and r.json() == {"ok": True, "status": "approved", "sent": {"dry_run": True}}
    (ev,) = events
    assert ev.kind == EventKind.approval_decided and ev.approval_id == a.id
    assert ev.text.startswith("owner approved request_rates with note: ok") and "dry run" in ev.text
    assert "accepted" not in ev.text


def test_live_approval_success_is_unchanged(monkeypatch, app_store, events):
    g = live_graph(monkeypatch)
    a = approval(app_store)
    r = decide(a.id)
    assert r.status_code == 200
    assert r.json() == {"ok": True, "status": "approved", "sent": {"status": "sent", "message_id": "wamid.ABC123"}}
    assert len(to_supplier(g)) == 1 and json.loads(g.requests[0].content)["text"]["body"] == a.preview_text
    (ev,) = events
    assert "WhatsApp accepted" in ev.text and "not sent" not in ev.text.lower()


FAILED = [httpx.Response(400, json={"error": {"message": "bad"}}), "connect", httpx.Response(302)]
UNKNOWN = ["timeout", httpx.Response(500), httpx.Response(503), httpx.Response(200, json={})]


@pytest.mark.parametrize("outcome,response", [("failed", x) for x in FAILED] + [("unknown", x) for x in UNKNOWN])
def test_send_failure_is_502_keeps_the_approval_and_never_resends(monkeypatch, caplog, app_store, events,
                                                                   outcome, response):
    caplog.set_level(logging.DEBUG)
    g = live_graph(monkeypatch, response)
    a = approval(app_store, qty_hint="126.73 kg")
    r = decide(a.id)
    assert r.status_code == 502
    detail = r.json()["detail"]
    assert isinstance(detail, str) and "approved" in detail.lower() and "not be resent automatically" in detail
    if outcome == "failed":
        assert "was not sent" in detail and "may already have been delivered" not in detail
    else:
        assert "may already have been delivered" in detail and "check" in detail.lower() and "before" in detail
    assert app_store.approvals[a.id].status == ApprovalStatus.approved
    assert len(g.requests) == 1  # exactly one POST, no retry
    (ev,) = events  # approval_decided still runs
    assert ev.kind == EventKind.approval_decided and ev.approval_id == a.id
    assert ev.text.startswith("owner approved request_rates")
    if outcome == "failed":
        assert "NOT sent" in ev.text and "uncertain" not in ev.text
    else:
        assert "uncertain" in ev.text and "may or may not" in ev.text and "NOT sent" not in ev.text
    assert "accepted" not in ev.text
    # a second approval attempt sends nothing and runs no second event
    assert decide(a.id).status_code == 409 and len(g.requests) == 1 and len(events) == 1
    seen = r.text + ev.text + caplog.text
    for secret in (TOKEN, SUPPLIER, "126.73", "Confidential", a.preview_text):
        assert secret not in seen, secret


def test_failed_send_still_runs_the_agent_and_tells_the_owner(monkeypatch, app_store):
    g = live_graph(monkeypatch, httpx.Response(400, json={}), httpx.Response(200, json=OK))
    script(monkeypatch, [{"tool": "notify_owner", "input": {"text": "The message to Sharma Steel was not sent."}}])
    a = approval(app_store)
    assert decide(a.id).status_code == 502
    assert len(to_supplier(g)) == 1
    (run,) = [x for x in app_store.runs.values()]
    assert "The message to Sharma Steel was not sent." in app_store.owner_outbox
    assert [json.loads(q.content)["to"] for q in g.requests] == [SUPPLIER, OWNER]  # owner notified, live


def test_live_rejection_sends_nothing(monkeypatch, app_store, events):
    g = live_graph(monkeypatch)
    a = approval(app_store)
    r = decide(a.id, approved=False)
    assert r.status_code == 200 and r.json() == {"ok": True, "status": "rejected", "sent": None}
    assert g.requests == [] and app_store.approvals[a.id].status == ApprovalStatus.rejected
    (ev,) = events
    assert ev.text == "owner rejected request_rates"


def test_live_leak_check_still_blocks_before_any_send(monkeypatch, app_store, events):
    g = live_graph(monkeypatch)
    a = approval(app_store, preview="Our margin is fine, rate 84")
    r = decide(a.id)
    assert r.status_code == 422 and "G7" in r.json()["detail"]
    assert g.requests == [] and events == [] and app_store.approvals[a.id].status == ApprovalStatus.rejected

# ================================================================ concurrent decisions: one winner, no duplicate send
class _SlowStatus(ApprovalRequest):
    """The first read of `status` in each thread (the pending check) waits for a second thread, or 0.5 s, so two
    decisions both see "pending" unless the check and the update are claimed together."""

    def __getattribute__(self, name):
        value = super().__getattribute__(name)  # read first, then pause: the reader keeps what it saw
        if name == "status":
            seen = object.__getattribute__(self, "__dict__").setdefault("_readers", set())  # not a model field
            me = threading.get_ident()
            if me not in seen:
                seen.add(me)
                try:
                    _SlowStatus.barrier.wait()
                except threading.BrokenBarrierError:
                    pass
        return value

def _race(app_store, *decisions):
    from fastapi import HTTPException
    from api import approvals
    _SlowStatus.barrier = threading.Barrier(2, timeout=0.5)
    for aid in {aid for aid, _ in decisions}:
        app_store.approvals[aid] = _SlowStatus(**app_store.approvals[aid].model_dump())
    results = [None] * len(decisions)

    def go(i, aid, approved):
        try:
            results[i] = approvals.decide(aid, approved, by="owner_dashboard")
        except HTTPException as e:
            results[i] = e.status_code

    threads = [threading.Thread(target=go, args=(i, aid, ok)) for i, (aid, ok) in enumerate(decisions)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    return results


def test_concurrent_approve_approve_has_one_winner_and_one_send(monkeypatch, app_store, events):
    g = live_graph(monkeypatch)
    a = approval(app_store)
    results = _race(app_store, (a.id, True), (a.id, True))
    assert sorted(results, key=str).count(409) == 1
    (win,) = [r for r in results if r != 409]
    assert win["status"] == "approved" and win["sent"]["status"] == "sent"
    assert len(g.requests) == 1 and len(events) == 1 and app_store.approvals[a.id].status == ApprovalStatus.approved


def test_concurrent_approve_reject_has_one_winner(monkeypatch, app_store, events):
    g = live_graph(monkeypatch)
    a = approval(app_store)
    results = _race(app_store, (a.id, True), (a.id, False))
    assert results.count(409) == 1 and len(events) == 1
    (win,) = [r for r in results if r != 409]
    final = app_store.approvals[a.id].status
    assert final.value == win["status"]
    assert len(g.requests) == (1 if final == ApprovalStatus.approved else 0)
    assert ("approved" in events[0].text) == (final == ApprovalStatus.approved)


def test_decision_lock_is_not_held_while_sending_or_running_the_agent(monkeypatch, app_store):
    from api import approvals
    a, other, third = approval(app_store), approval(app_store), approval(app_store)
    done = []

    def decide_elsewhere(aid):
        t = threading.Thread(target=lambda: done.append(approvals.decide(aid, False, by="owner_dashboard")["status"]))
        t.start()
        t.join(2)  # would time out if the lock were still held

    live(monkeypatch)
    real = httpx.Client

    def handler(req):
        decide_elsewhere(other.id)
        return httpx.Response(200, json=OK)

    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(api.deps, "process_event", lambda ev: decide_elsewhere(third.id) if ev.approval_id == a.id
                        else None)
    assert approvals.decide(a.id, True, by="owner_dashboard")["status"] == "approved"
    assert done == ["rejected", "rejected"]


# ================================================================ follow-up run errors never hide the send outcome
@pytest.fixture
def failing_followup(monkeypatch):
    got = []

    def boom(ev):
        got.append(ev)
        raise RuntimeError(f"agent crashed {SUPPLIER} {TOKEN}")

    monkeypatch.setattr(api.deps, "process_event", boom)
    return got


@pytest.mark.parametrize("outcome,response", [("failed", httpx.Response(400, json={})), ("unknown", "timeout")])
def test_followup_error_after_a_failed_send_keeps_the_502(monkeypatch, caplog, app_store, failing_followup,
                                                          outcome, response):
    caplog.set_level(logging.DEBUG)
    g = live_graph(monkeypatch, response)
    a = approval(app_store)
    r = decide(a.id)
    assert r.status_code == 502
    detail = r.json()["detail"]
    assert ("may already have been delivered" in detail) == (outcome == "unknown")
    assert len(failing_followup) == 1 and len(g.requests) == 1  # follow-up attempted, nothing resent
    assert app_store.approvals[a.id].status == ApprovalStatus.approved
    assert "follow-up" in caplog.text and "RuntimeError" in caplog.text
    for secret in (TOKEN, SUPPLIER, a.preview_text):
        assert secret not in caplog.text + r.text


def test_followup_error_after_a_successful_send_still_reports_what_was_sent(monkeypatch, app_store, failing_followup):
    g = live_graph(monkeypatch)
    a = approval(app_store)
    r = decide(a.id)
    assert r.status_code == 200
    assert r.json() == {"ok": True, "status": "approved", "sent": {"status": "sent", "message_id": "wamid.ABC123"}}
    assert len(g.requests) == 1 and len(failing_followup) == 1


# ================================================================ WhatsApp Approve button: owner hears about failures
def _sent_to(g):
    return [(json.loads(q.content)["to"], json.loads(q.content).get("text", {}).get("body")) for q in g.requests]


@pytest.mark.parametrize("outcome,response,words", [
    ("failed", httpx.Response(400, json={}), "was not sent"),
    ("unknown", "timeout", "may already have been delivered"),
])
def test_whatsapp_approve_failure_tells_the_owner_once(monkeypatch, caplog, app_store, events, outcome, response,
                                                       words):
    caplog.set_level(logging.DEBUG)
    g = live_graph(monkeypatch, response, httpx.Response(200, json=OK))
    a = approval(app_store, qty_hint="126.73 kg")
    assert whatsapp.handle_button(OWNER, f"approve:{a.id}")["status_code"] == 502  # never raises into the webhook
    sent = _sent_to(g)
    assert [to for to, _ in sent] == [SUPPLIER, OWNER]
    note = sent[1][1]
    assert words in note and "not be resent automatically" in note
    assert ("may already have been delivered" in note) == (outcome == "unknown")
    assert "126.73" not in note and "Confidential" not in note and SUPPLIER not in note
    assert app_store.approvals[a.id].status == ApprovalStatus.approved and len(events) == 1
    assert SUPPLIER not in caplog.text and TOKEN not in caplog.text


def test_failed_owner_notification_is_not_retried_or_looped(monkeypatch, caplog, app_store, events):
    caplog.set_level(logging.DEBUG)
    g = live_graph(monkeypatch, httpx.Response(400, json={}), httpx.Response(400, json={}))
    a = approval(app_store)
    assert whatsapp.handle_button(OWNER, f"approve:{a.id}")["status_code"] == 502
    assert [to for to, _ in _sent_to(g)] == [SUPPLIER, OWNER]  # one owner attempt, nothing more
    assert app_store.approvals[a.id].status == ApprovalStatus.approved
    assert "owner could not be told" in caplog.text and TOKEN not in caplog.text and SUPPLIER not in caplog.text


def test_whatsapp_approve_success_and_reject_send_no_failure_note(monkeypatch, app_store, events):
    g = live_graph(monkeypatch)
    a, b = approval(app_store), approval(app_store)
    whatsapp.handle_button(OWNER, f"approve:{a.id}")
    whatsapp.handle_button(OWNER, f"reject:{b.id}")
    assert [to for to, _ in _sent_to(g)] == [SUPPLIER]
    assert app_store.approvals[b.id].status == ApprovalStatus.rejected


def test_non_owner_approve_button_sends_nothing(monkeypatch, app_store, events):
    g = live_graph(monkeypatch)
    a = approval(app_store)
    whatsapp.handle_button(SUPPLIER, f"approve:{a.id}")
    assert g.requests == [] and events == [] and app_store.approvals[a.id].status == ApprovalStatus.pending
