"""T2.3 both-store integration: the real app (routes, WhatsApp handlers, approvals, agent loop with a scripted
FakeLLM, the real engine) on InMemoryStore AND on SqlStore (a temporary SQLite file). OWNER: Tarang.

get_store is overridden per test (api.deps and api.main), the LLM is a FakeLLM, WhatsApp runs in dry run or against
an httpx.MockTransport (real network is blocked), and STT is the fake provider. Nothing leaves the machine.
On the sql side, `app.peer()` opens an independent SqlStore on the same file: what it reads was committed.
"""
from __future__ import annotations

import json
import threading
from datetime import date, datetime, timedelta
from decimal import Decimal as D

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import api.deps
import api.main
from agent import guardrails
from agent.llm import FakeLLM
from api import approvals, whatsapp
from api.tests import business_clock as bc
from shared.models import (AgentEvent, ApprovalRequest, ApprovalStatus, Basis, Channel, EventKind, GstMode,
                           QuoteDraft, RawInput, Rate, StepType, Unit)
import os as _os  # noqa: E402
from agent.templates import render as _render  # noqa: E402

# T3.4: a rate request exactly as request_rates renders it (approval-time checks refuse anything else)
RATE_REQUEST = _render("request_rates_no_qty", party_name="Sharma Steel", material="MS angle",
                       unit_name=_os.environ["UNIT_NAME"])

OWNER = "910000000099"  # fake demo numbers
SUPPLIER = "910000000001"  # s_sharma in the seed
BUYER = "910000000021"  # b_auto
ATTACKER = "919999999999"
TOKEN = "placeholder-token-not-real"
OK = {"messaging_product": "whatsapp", "contacts": [{"wa_id": SUPPLIER}], "messages": [{"id": "wamid.ABC123"}]}
client = TestClient(api.main.app)


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k, v in {"WHATSAPP_DRY_RUN": "1", "WHATSAPP_TOKEN": TOKEN, "WHATSAPP_PHONE_NUMBER_ID": "123456789012345",
                 "WHATSAPP_GRAPH_URL": "https://graph.facebook.com/v21.0", "WHATSAPP_APP_SECRET": "",
                 "USE_FAKE_LLM": "1", "STT_PROVIDER": "fake", "OWNER_PHONE": OWNER}.items():
        monkeypatch.setenv(k, v)

    def no_network(self, request):
        raise AssertionError(f"real network call attempted to {request.url.host}")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    whatsapp._clear_transport_log()
    yield
    whatsapp._clear_transport_log()


class App:
    def __init__(self, kind, store, url=None):
        self.kind, self.store, self.url, self._opened = kind, store, url, []

    def peer(self):
        """memory: the same store. sql: an independent SqlStore on the same database file."""
        if self.kind == "memory":
            return self.store
        from api.store_sql import SqlStore
        s = SqlStore(self.url, owner_phone=OWNER)
        self._opened.append(s)
        return s

    def close(self):
        for s in self._opened + ([self.store] if self.kind == "sql" else []):
            s.close()


@pytest.fixture(params=["memory", "sql"])
def app(request, tmp_path, monkeypatch):
    if request.param == "memory":
        a = App("memory", api.deps._seeded_store())
    else:
        from api.store_sql import SqlStore
        url = f"sqlite:///{(tmp_path / 'flows.db').as_posix()}"
        s = SqlStore(url, owner_phone=OWNER)
        s.seed()
        a = App("sql", s, url)
    monkeypatch.setattr(api.deps, "get_store", lambda: a.store)
    monkeypatch.setattr(api.main, "get_store", lambda: a.store)
    yield a
    a.close()


class LazyLLM(FakeLLM):
    """FakeLLM whose tool inputs may be callables, filled in when the turn is played."""

    def chat(self, system, messages, tools):
        if self.script and isinstance(self.script[0], dict) and "input" in self.script[0]:
            self.script[0]["input"] = {k: (v() if callable(v) else v) for k, v in self.script[0]["input"].items()}
        return super().chat(system, messages, tools)


def script(monkeypatch, *runs, extractions=None):
    """Each process_event gets the next script (then an empty one: the model just ends the run)."""
    queue = [list(r) for r in runs]
    monkeypatch.setattr(api.deps, "get_llm", lambda: LazyLLM(queue.pop(0) if queue else [], extractions))


@pytest.fixture
def events(monkeypatch):
    got = []
    monkeypatch.setattr(api.deps, "process_event", got.append)
    return got


class FakeGraph:
    def __init__(self, *responses, on_request=None):
        self.responses = list(responses or [httpx.Response(200, json=OK)])
        self.requests: list[httpx.Request] = []
        self.on_request = on_request

    def __call__(self, req):
        self.requests.append(req)
        if self.on_request:
            self.on_request(req)
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if item == "timeout":
            raise httpx.ReadTimeout("timed out", request=req)
        return item


def live_graph(monkeypatch, *responses, on_request=None):
    monkeypatch.setenv("WHATSAPP_DRY_RUN", "0")
    g, real = FakeGraph(*responses, on_request=on_request), httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(g), **kw))
    return g


def to(g, phone):
    return [q for q in g.requests if json.loads(q.content)["to"] == phone]


def sent(to_phone=None, kind=None):
    return [e for e in whatsapp.transport_log()
            if (to_phone is None or e["to"] == whatsapp.mask_phone(to_phone)) and (kind is None or e["kind"] == kind)]


def add_approval(store, preview=None, **kw):
    a = ApprovalRequest(**{"id": store.new_id("appr"), "run_id": "run_x", "action": "request_rates",
                           "args": {"material": "MS angle", "qty_hint": None},
                           "preview_text": preview or RATE_REQUEST, "to_party_id": "s_sharma",
                           "created_at": datetime(2026, 12, 6, 10), **kw})
    store.add_approval(a)
    return a


def awaiting_rate(store, rate="83.10", party_id="s_sharma"):
    r = Rate(party_id=party_id, material="MS angle", rate_per_kg_ex_gst=D(rate), gst_pct=D("18"),
             basis=Basis.delivered, quoted_on=date.today(), valid_until=date.today() + timedelta(days=5))
    return store.add_rate(r)


def owner_event(store, text="Get Sharma's rate"):
    return AgentEvent(id=store.new_id("ev"), kind=EventKind.owner_message, text=text, created_at=datetime.now())


# ================================================================ inbound messages and the dashboard trace
def test_inbound_text_runs_the_agent_and_the_dashboard_reads_it_back(app, monkeypatch):
    script(monkeypatch, [{"tool": "notify_owner", "input": {"text": "Sharma Steel sent a message."}}])
    r = client.post("/simulate/message", json={"from_phone": SUPPLIER, "text": "MS angle rate kal bhejunga"})
    assert r.status_code == 200
    body = r.json()
    s = app.peer()
    raw = s.get_raw_input(body["raw_input_id"])
    assert (raw.text, raw.party_id, raw.channel) == ("MS angle rate kal bhejunga", "s_sharma", Channel.simulate)
    assert s.recent_messages("s_sharma")[-1].id == raw.id
    (run,) = s.list_runs()
    assert run.id == body["run_id"] and run.status == body["status"] == "done" and run.ended_at is not None
    runs = client.get("/runs").json()
    assert runs == [run.model_dump(mode="json")]
    steps = client.get(f"/runs/{run.id}/steps").json()
    assert steps == [st.model_dump(mode="json") for st in s.steps_for(run.id)]
    assert [st["idx"] for st in steps] == list(range(len(steps))) and "notify_owner" in [st["name"] for st in steps]
    assert client.get("/owner/outbox").json() == s.owner_messages() == ["Sharma Steel sent a message."]
    (note,) = sent(OWNER)  # the owner heard it on WhatsApp (dry run)
    assert note["body"] == "Sharma Steel sent a message." and note["status"] == "dry_run"


def test_voice_note_transcript_is_stored_with_the_message(app, monkeypatch):
    from agent.evals.fixtures import FAKE_TRANSCRIPTS
    script(monkeypatch)
    r = client.post("/simulate/message", json={"from_phone": SUPPLIER, "media_id": "demo_voice_sharma"})
    raw = app.peer().get_raw_input(r.json()["raw_input_id"])
    assert raw.channel == Channel.voice and raw.media_id == "demo_voice_sharma"
    assert raw.text == FAKE_TRANSCRIPTS["demo_voice_sharma"]


def test_transcribe_voice_tool_persists_through_save_raw_input(app, monkeypatch):
    """Pallavi's read_tools._save_transcript, unchanged: it finds save_raw_input on the store and calls it."""
    from agent.evals.fixtures import FAKE_TRANSCRIPTS
    from agent.registry import ToolContext
    from agent.tools import read_tools
    app.store.save_raw_input(RawInput(id="raw_vx", party_id="t_b", channel=Channel.voice,
                                      media_id="demo_voice_transport_b", received_at=datetime.now()))
    monkeypatch.setattr(read_tools, "_download_media", lambda media_id: (b"audio", "audio/ogg"))
    ev = AgentEvent(id="ev_v", kind=EventKind.inbound_message, party_id="t_b", raw_input_id="raw_vx",
                    created_at=datetime.now())
    ctx = ToolContext(run_id="run_v", event=ev, store=app.store, llm=None, settings=app.store.settings(),
                      seen_numbers=set())
    res = read_tools.transcribe_voice(read_tools.TranscribeIn(raw_input_id="raw_vx"), ctx)
    assert res.ok and res.data["transcript"] == FAKE_TRANSCRIPTS["demo_voice_transport_b"]
    assert app.peer().get_raw_input("raw_vx").text == FAKE_TRANSCRIPTS["demo_voice_transport_b"]


def test_dashboard_parties_come_from_list_parties_without_phones(app):
    got = client.get("/parties").json()
    assert got == [p.model_dump(mode="json", exclude={"phone"}) for p in app.store.list_parties()]
    assert len(got) == 9 and not any("phone" in p for p in got)


# ================================================================ rate staging, read-back, Confirm and Wrong
def test_staged_rate_is_read_back_and_the_owner_confirm_button_confirms_it(app, monkeypatch):
    s = app.store
    draft = QuoteDraft(party_kind="supplier", material="MS angle", rate=D("83.50"), unit=Unit.kg,
                       gst_mode=GstMode.excluded, gst_pct=D("18"), basis=Basis.delivered,
                       valid_until=date.today() + timedelta(days=5), is_written=True)
    extracted = lambda: next(st.payload["data"] for st in s.steps_for(s.list_runs()[0].id)  # noqa: E731
                             if st.type == StepType.tool_result and st.name == "extract_quote")
    text = "MS angle 83.50 delivered, GST 18% extra"
    script(monkeypatch, [{"tool": "extract_quote", "input": {"text": text, "party_kind": "supplier"}},
                         {"tool": "stage_rate", "input": {"draft": extracted}},
                         {"text": "Staged."}], extractions={"QuoteDraft": [draft]})
    assert client.post("/simulate/message", json={"from_phone": SUPPLIER, "text": text}).status_code == 200
    (staged,) = [r for r in s.rates_for("MS angle", include_unconfirmed=True) if not r.confirmed_by_owner]
    rid = staged.id
    assert staged.rate_per_kg_ex_gst == D("83.50") and staged.party_id == "s_sharma"
    (readback,) = sent(OWNER, "buttons")
    assert readback["button_ids"] == (f"confirm_rate:{rid}", f"reject_rate:{rid}")
    assert "Rs 83.50 per kg before GST" in readback["body"]
    row = next(x for x in client.get("/rates").json() if x["id"] == rid)
    assert row["confirmed_by_owner"] is False and row["party_name"] == "Sharma Steel"
    assert rid not in [r.id for r in s.rates_for("MS angle")]  # costing does not see it yet

    whatsapp.handle_button(SUPPLIER, f"confirm_rate:{rid}")  # not the owner: ignored
    assert app.peer().get_rate(rid).confirmed_by_owner is False
    whatsapp.handle_button(OWNER, f"confirm_rate:{rid}")
    assert app.peer().get_rate(rid).confirmed_by_owner is True
    assert rid in [r.id for r in app.peer().rates_for("MS angle")]
    assert client.post(f"/rates/{rid}/confirm").status_code == 200  # same decision again
    assert client.post(f"/rates/{rid}/reject").status_code == 409


def test_wrong_button_rejects_for_good_and_asks_once(app, monkeypatch):
    rid = awaiting_rate(app.store)
    script(monkeypatch, [{"tool": "notify_owner", "input": {"text": "What was wrong with that rate?"}}])
    whatsapp.handle_button(OWNER, f"reject_rate:{rid}")
    s = app.peer()
    assert s.get_rate(rid).rejected_by_owner is True
    assert s.owner_messages()[-1] == "What was wrong with that rate?"
    runs = len(s.list_runs())
    assert client.post(f"/rates/{rid}/confirm").status_code == 409
    assert client.post(f"/rates/{rid}/reject").status_code == 200
    whatsapp.handle_button(OWNER, f"reject_rate:{rid}")
    assert len(app.peer().list_runs()) == runs  # repeats start nothing
    assert rid not in [x["id"] for x in client.get("/rates").json()]
    assert [x["rejected_by_owner"] for x in client.get("/rates", params={"include_rejected": True}).json()
            if x["id"] == rid] == [True]
    fresh = app.peer()  # sql: a new connection to the file
    assert rid not in [r.id for r in fresh.rates_for("MS angle", include_unconfirmed=True)]
    assert fresh.decide_rate(rid, confirm=True) == "conflict"


# ================================================================ approvals
def test_agent_approval_is_previewed_and_a_dry_run_approval_sends_it_once(app, monkeypatch):
    script(monkeypatch, [{"tool": "request_rates", "input": {"party_ids": ["s_sharma"], "material": "MS angle"}}])
    run = api.deps.process_event(owner_event(app.store))
    assert run.status == "waiting_approval"
    (a,) = app.peer().list_approvals("pending")
    assert a.to_party_id == "s_sharma" and a.run_id == run.id
    assert client.get("/approvals").json() == [a.model_dump(mode="json")]
    (card,) = sent(OWNER, "buttons")
    assert card["button_ids"] == (f"approve:{a.id}", f"reject:{a.id}") and a.preview_text in card["body"]

    r = client.post(f"/approvals/{a.id}/decide", json={"approved": True, "note": "ok"})
    assert r.status_code == 200 and r.json() == {"ok": True, "status": "approved", "sent": {"dry_run": True}}
    (out,) = sent(SUPPLIER)
    assert out["body"] == a.preview_text
    got = app.peer().get_approval(a.id)
    assert (got.status, got.decided_by, got.owner_note) == (ApprovalStatus.approved, "owner_dashboard", "ok")
    assert client.post(f"/approvals/{a.id}/decide", json={"approved": True}).status_code == 409
    assert len(sent(SUPPLIER)) == 1
    assert [x["id"] for x in client.get("/approvals", params={"status": "approved"}).json()] == [a.id]
    assert client.get("/approvals").json() == []


def test_rejection_sends_nothing_and_is_stored(app, events):
    a = add_approval(app.store)
    r = client.post(f"/approvals/{a.id}/decide", json={"approved": False, "note": "not now"})
    assert r.status_code == 200 and r.json() == {"ok": True, "status": "rejected", "sent": None}
    assert sent(SUPPLIER) == [] and events[0].text == "owner rejected request_rates with note: not now"
    got = app.peer().get_approval(a.id)
    assert (got.status, got.owner_note) == (ApprovalStatus.rejected, "not now")


@pytest.mark.parametrize("outcome, response", [("failed", httpx.Response(400, json={})), ("unknown", "timeout")])
def test_failed_or_uncertain_send_is_502_the_approval_stands_and_nothing_is_resent(app, monkeypatch, events,
                                                                                    outcome, response):
    g = live_graph(monkeypatch, response)
    a = add_approval(app.store)
    r = client.post(f"/approvals/{a.id}/decide", json={"approved": True})
    assert r.status_code == 502 and "not be resent automatically" in r.json()["detail"]
    assert ("may already have been delivered" in r.json()["detail"]) == (outcome == "unknown")
    assert app.peer().get_approval(a.id).status == ApprovalStatus.approved
    assert len(to(g, SUPPLIER)) == 1 and len(events) == 1
    assert ("NOT sent" in events[0].text) == (outcome == "failed")
    assert client.post(f"/approvals/{a.id}/decide", json={"approved": True}).status_code == 409
    assert len(g.requests) == 1 and len(events) == 1


def test_the_decision_is_committed_before_the_send_starts(app, monkeypatch, events):
    seen = []
    a = add_approval(app.store)
    peer = app.peer()
    live_graph(monkeypatch, on_request=lambda req: seen.append(peer.get_approval(a.id).status))
    assert client.post(f"/approvals/{a.id}/decide", json={"approved": True}).status_code == 200
    assert seen == [ApprovalStatus.approved]


def test_leak_check_blocks_before_any_send_and_stores_the_rejection(app, monkeypatch, events):
    g = live_graph(monkeypatch)
    a = add_approval(app.store, preview="Our margin is fine, rate 84")
    r = client.post(f"/approvals/{a.id}/decide", json={"approved": True})
    assert r.status_code == 422 and "G7" in r.json()["detail"]
    assert g.requests == [] and events == []
    got = app.peer().get_approval(a.id)
    assert (got.status, got.decided_by) == (ApprovalStatus.rejected, "owner_dashboard")
    assert client.post(f"/approvals/{a.id}/decide", json={"approved": True}).status_code == 409


def test_a_leak_blocked_request_that_loses_the_race_overwrites_nothing(app, monkeypatch, events):
    g = live_graph(monkeypatch)
    a = add_approval(app.store)
    other = app.peer()

    def check_then_lose(text, secrets):
        # another decision lands between this request's check and its claim
        assert other.decide_approval(a.id, ApprovalStatus.approved, by="owner_whatsapp", note="first") is not None
        return guardrails.Block("G7", "outbound text mentions 'margin'")
    monkeypatch.setattr(guardrails, "check_outbound", check_then_lose)
    r = client.post(f"/approvals/{a.id}/decide", json={"approved": True})
    assert r.status_code == 409
    got = app.peer().get_approval(a.id)
    assert (got.status, got.decided_by, got.owner_note) == (ApprovalStatus.approved, "owner_whatsapp", "first")
    assert g.requests == [] and events == []


def _race(app, monkeypatch, *decisions):
    """Each thread decides through approvals.decide with its own store: sql = an independent SqlStore per thread."""
    local = threading.local()
    peers = [app.peer() for _ in decisions]

    def store_for_thread():
        return getattr(local, "store", app.store)
    monkeypatch.setattr(api.deps, "get_store", store_for_thread)
    barrier, results = threading.Barrier(len(decisions)), [None] * len(decisions)

    def go(i, aid, ok):
        local.store = peers[i]
        barrier.wait()
        try:
            results[i] = approvals.decide(aid, ok, by=f"t{i}")
        except HTTPException as e:
            results[i] = e.status_code
    threads = [threading.Thread(target=go, args=(i, aid, ok)) for i, (aid, ok) in enumerate(decisions)]
    [t.start() for t in threads]
    [t.join(20) for t in threads]
    return results


def test_concurrent_approve_approve_sends_once(app, monkeypatch, events):
    g = live_graph(monkeypatch)
    for _ in range(3):
        a = add_approval(app.store)
        results = _race(app, monkeypatch, *[(a.id, True)] * 4)
        assert results.count(409) == 3
        (win,) = [x for x in results if x != 409]
        assert win["status"] == "approved" and win["sent"]["status"] == "sent"
        assert app.peer().get_approval(a.id).status == ApprovalStatus.approved
    assert len(to(g, SUPPLIER)) == 3 and len(events) == 3


def test_concurrent_approve_reject_has_one_winner_and_sends_only_if_approved(app, monkeypatch, events):
    g = live_graph(monkeypatch)
    for _ in range(3):
        before = len(g.requests)
        a = add_approval(app.store)
        results = _race(app, monkeypatch, (a.id, True), (a.id, False), (a.id, True), (a.id, False))
        assert results.count(409) == 3
        (win,) = [x for x in results if x != 409]
        final = app.peer().get_approval(a.id).status
        assert final.value == win["status"]
        assert len(g.requests) - before == (1 if final == ApprovalStatus.approved else 0)


def test_only_the_owner_can_approve_on_whatsapp(app, monkeypatch, events):
    g = live_graph(monkeypatch)
    a = add_approval(app.store)
    whatsapp.handle_button(SUPPLIER, f"approve:{a.id}")
    assert g.requests == [] and events == [] and app.peer().get_approval(a.id).status == ApprovalStatus.pending
    whatsapp.handle_button(OWNER, f"approve:{a.id}")
    assert len(to(g, SUPPLIER)) == 1 and app.peer().get_approval(a.id).decided_by == "owner_whatsapp"


def test_approval_card_uses_the_stored_record_and_skips_decided_ones(app):
    a = add_approval(app.store)
    stored_text = a.preview_text
    a.preview_text, a.to_party_id = "Namaste Gupta Metals ji. Changed after saving.", "s_gupta"  # the captured copy
    (e,) = whatsapp.deliver_run_notifications(app.store, [], [], [a])
    assert stored_text in e["body"] and "Sharma Steel" in e["body"]
    assert "Changed after saving" not in e["body"] and "Gupta Metals" not in e["body"]
    app.store.decide_approval(a.id, ApprovalStatus.rejected, by="owner_dashboard")
    assert whatsapp.deliver_run_notifications(app.store, [], [], [a]) == []  # the captured copy still says pending


def test_a_duplicate_approval_cannot_cause_a_second_send(app, monkeypatch, events):
    g = live_graph(monkeypatch)
    a = add_approval(app.store)
    assert client.post(f"/approvals/{a.id}/decide", json={"approved": True}).status_code == 200
    with pytest.raises(ValueError):  # re-adding it as pending (same or new text) is refused
        app.store.add_approval(a.model_copy(update={"status": ApprovalStatus.pending,
                                                    "preview_text": "Namaste ji. Second message."}))
    assert client.post(f"/approvals/{a.id}/decide", json={"approved": True}).status_code == 409
    with pytest.raises(HTTPException) as err:  # the button path: 409 is re-raised for the webhook task to log
        whatsapp.handle_button(OWNER, f"approve:{a.id}")
    assert err.value.status_code == 409
    assert len(to(g, SUPPLIER)) == 1 and json.loads(g.requests[0].content)["text"]["body"] == a.preview_text
    assert len(events) == 1 and app.peer().get_approval(a.id).status == ApprovalStatus.approved


def test_the_text_sent_is_exactly_the_text_the_leak_check_passed(app, monkeypatch, events):
    g = live_graph(monkeypatch)
    a = add_approval(app.store)
    checked, real_check = [], guardrails.check_outbound

    def recording_check(text, secrets):
        checked.append(text)
        try:  # an attempt to swap the message between the check and the claim is refused
            app.peer().add_approval(a.model_copy(update={"preview_text": "Namaste ji. Swapped text, margin 30%."}))
        except ValueError:
            pass
        return real_check(text, secrets)
    monkeypatch.setattr(guardrails, "check_outbound", recording_check)
    assert client.post(f"/approvals/{a.id}/decide", json={"approved": True}).status_code == 200
    (req,) = g.requests
    assert checked == [a.preview_text] == [json.loads(req.content)["text"]["body"]]
    assert json.loads(req.content)["to"] == SUPPLIER


# ================================================================ settings and the owner's identity
def test_settings_are_masked_saved_and_never_change_the_owner(app, events):
    got = client.get("/settings").json()
    assert got["owner_phone"] == whatsapp.mask_phone(OWNER)
    r = client.put("/settings", json={**got, "floor_pct": "0.17"})  # the masked number goes back unchanged
    assert r.status_code == 200 and r.json()["owner_phone"] == whatsapp.mask_phone(OWNER)
    assert r.json()["floor_pct"] == "0.17"
    r = client.put("/settings", json={**got, "floor_pct": "0.18", "owner_phone": ATTACKER})
    assert r.status_code == 200 and ATTACKER not in r.text
    s = app.peer()
    assert s.settings().owner_phone == OWNER and s.settings().floor_pct == D("0.18")
    a = add_approval(app.store)
    whatsapp.handle_button(ATTACKER, f"approve:{a.id}")  # still not the owner
    assert app.peer().get_approval(a.id).status == ApprovalStatus.pending
    whatsapp.handle_button(OWNER, f"reject:{a.id}")
    assert app.peer().get_approval(a.id).status == ApprovalStatus.rejected


def test_saved_settings_survive_a_restart(app):
    if app.kind == "memory":
        pytest.skip("InMemoryStore keeps nothing across a restart by design")
    got = client.get("/settings").json()
    assert client.put("/settings", json={**got, "floor_pct": "0.16", "target_pct": "0.21"}).status_code == 200
    app.store.close()
    from api.store_sql import SqlStore
    again = SqlStore(app.url, owner_phone=OWNER)
    app._opened.append(again)
    assert (again.settings().floor_pct, again.settings().target_pct) == (D("0.16"), D("0.21"))
    assert again.settings().owner_phone == OWNER


# ================================================================ end to end: enquiry, real engine costing, quote
def test_enquiry_is_costed_by_the_engine_and_the_quote_goes_out_after_approval(app, monkeypatch):
    from agent.tools.math_tools import find_recipe
    from engine import cost_enquiry
    s = app.store
    # One business timeline (the seed rates are fresh on this day): the enquiry is created through POST /enquiries at
    # bc.NOW (api.main's clock; its own enquiry_created event carries the same moment), costed and drafted on that
    # day, and the owner's decision re-costs and checks expiry on that day too (approvals._today, api.main._today).
    day = bc.BUSINESS_DAY
    bc.pin_decision_day(monkeypatch, day)
    enquiry_clock = bc.pin_module_clock(monkeypatch, "api.main")
    script(monkeypatch, [])  # the run POST /enquiries starts: the model just ends it
    eid = client.post("/enquiries", json={"buyer_id": "b_auto", "product": "steel bracket", "qty": 500,
                                          "place": "Pune", "freight_payer": "buyer",
                                          "buyer_price": "120"}).json()["enquiry_id"]
    bc.assert_clock_used(enquiry_clock, "POST /enquiries")
    assert app.peer().get_enquiry(eid).created_at == bc.NOW
    suggested = lambda: str(next(p.price for p in s.get_result(eid).price_points  # noqa: E731
                                 if p.name == "suggested"))
    script(monkeypatch, [{"tool": "cost_enquiry", "input": {"enquiry_id": eid}},
                         {"tool": "notify_owner", "input": {"text": "Enquiry costed. Drafting the quote."}},
                         {"tool": "draft_quote", "input": {"enquiry_id": eid, "price_per_piece": suggested}}])
    run = api.deps.process_event(AgentEvent(id=s.new_id("ev"), kind=EventKind.enquiry_created, enquiry_id=eid,
                                            created_at=bc.NOW))
    assert run.status == "waiting_approval"

    peer = app.peer()
    e, res = peer.get_enquiry(eid), peer.get_result(eid)
    recipe = find_recipe(peer, e.product)
    direct = cost_enquiry(e, peer.rates_for(recipe.material), peer.freight_rates(), recipe, peer.settings(), day)
    assert res.expected_cost == direct.expected_cost == D("99.36")  # seed-only, as in engine/tests/test_cost.py
    assert (res.worst_cost, res.walk_away) == (direct.worst_cost, direct.walk_away)
    assert [(p.name, p.price, p.light) for p in res.price_points] == \
        [(p.name, p.price, p.light) for p in direct.price_points]
    api_res = client.get(f"/enquiries/{eid}/result").json()
    assert D(api_res["walk_away"]) == direct.walk_away and D(api_res["worst_cost"]) == direct.worst_cost

    (a,) = peer.list_approvals("pending")
    assert a.action == "send_quote" and a.to_party_id == "b_auto" and a.args["price_per_piece"] == suggested()
    r = client.post(f"/approvals/{a.id}/decide", json={"approved": True})
    assert r.status_code == 200 and r.json()["sent"] == {"dry_run": True}
    (quote,) = sent(BUYER)
    assert quote["body"] == a.preview_text and str(direct.walk_away) not in quote["body"]


def test_list_enquiries_sorts_mixed_naive_and_aware_timestamps(app):
    """Live regression: agent-created enquiries carry naive created_at, hosted direct creates aware UTC.
    list_enquiries must not raise TypeError comparing them, and newest-first order must hold across both."""
    from datetime import timezone
    from shared.models import Enquiry
    s = app.store
    naive_old = Enquiry(id="enq_naive_old", buyer_id=None, product="steel bracket", qty=1, place="Pune",
                        freight_payer="buyer", created_at=datetime(2026, 12, 10, 10, 0))  # naive
    aware_mid = Enquiry(id="enq_aware_mid", buyer_id=None, product="steel bracket", qty=1, place="Pune",
                        freight_payer="buyer", created_at=datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc))
    naive_new = Enquiry(id="enq_naive_new", buyer_id=None, product="steel bracket", qty=1, place="Pune",
                        freight_payer="buyer", created_at=datetime(2026, 12, 14, 10, 0))  # naive, newest
    for e in (naive_old, aware_mid, naive_new):
        s.add_enquiry(e)
    ids = [e.id for e in app.peer().list_enquiries()]
    assert ids.index("enq_naive_new") < ids.index("enq_aware_mid") < ids.index("enq_naive_old")
    # Stored values are returned unchanged (reads never rewrite records).
    assert app.peer().get_enquiry("enq_naive_new").created_at.tzinfo is None
    assert app.peer().get_enquiry("enq_aware_mid").created_at.tzinfo is not None


def test_seeded_recipe_costs_a_real_stored_enquiry_and_missing_recipe_is_safe(app):
    """Hosted costing with the seeded recipe ('steel bracket') + seeded confirmed rates produces a real stored
    result; an unconfigured product fails cleanly with an ask-the-owner tool error, saving nothing."""
    from agent.registry import ToolContext
    from agent.tools.math_tools import CostIn, cost_enquiry_tool
    from shared.models import AgentEvent, Enquiry, EventKind
    s = app.store
    probe = Enquiry(id="enq_cost_probe", buyer_id=None, product="steel bracket", qty=200, place="Pune",
                    freight_payer="buyer", created_at=datetime(2026, 12, 8, 10, 0))
    s.add_enquiry(probe)
    ev = AgentEvent(id="ev_cost_probe", kind=EventKind.enquiry_created, enquiry_id=probe.id,
                    created_at=datetime(2026, 12, 8, 10, 0))
    ctx = ToolContext(run_id="probe", event=ev, store=s, llm=None, settings=s.settings(), seen_numbers=set())
    res = cost_enquiry_tool(CostIn(enquiry_id=probe.id), ctx)
    assert res.ok, res.error
    stored = app.peer().get_result(probe.id)
    assert stored is not None and stored.expected_cost > 0 and stored.price_points
    # Missing recipe: safe, explicit, nothing stored.
    orphan = Enquiry(id="enq_no_recipe", buyer_id=None, product="unobtainium widget", qty=5, place="Pune",
                     freight_payer="buyer", created_at=datetime(2026, 12, 8, 10, 0))
    s.add_enquiry(orphan)
    ev2 = AgentEvent(id="ev_cost_probe2", kind=EventKind.enquiry_created, enquiry_id=orphan.id,
                     created_at=datetime(2026, 12, 8, 10, 0))
    ctx2 = ToolContext(run_id="probe2", event=ev2, store=s, llm=None, settings=s.settings(), seen_numbers=set())
    res2 = cost_enquiry_tool(CostIn(enquiry_id=orphan.id), ctx2)
    assert not res2.ok and "no recipe for unobtainium widget" in (res2.error or "")
    assert app.peer().get_result(orphan.id) is None


def test_saved_recipe_makes_a_new_product_costable(app):
    """Recipes were seed-only at baseline (no agent tool, no API, no UI). The hosted Settings editor saves via
    store.save_recipe; a product with a saved recipe then costs end-to-end, an unsaved one still refuses."""
    from decimal import Decimal as D
    from agent.registry import ToolContext
    from agent.tools.math_tools import CostIn, cost_enquiry_tool
    from shared.models import AgentEvent, Enquiry, EventKind, Recipe
    s = app.store
    s.save_recipe(Recipe(product="gate frame", material="MS angle", kg_per_piece=D("1.2"),
                         conversion_cost_per_piece=D("40")))
    assert app.peer().recipe_for("gate frame") is not None
    assert any(r.product == "gate frame" for r in app.peer().list_recipes())
    e = Enquiry(id="enq_gate", buyer_id=None, product="gate frame", qty=50, place="Pune",
                freight_payer="buyer", created_at=datetime(2026, 12, 8, 10, 0))
    s.add_enquiry(e)
    ev = AgentEvent(id="ev_gate", kind=EventKind.enquiry_created, enquiry_id=e.id, created_at=e.created_at)
    ctx = ToolContext(run_id="gate", event=ev, store=s, llm=None, settings=s.settings(), seen_numbers=set())
    res = cost_enquiry_tool(CostIn(enquiry_id=e.id), ctx)
    assert res.ok, res.error
    assert app.peer().get_result(e.id) is not None
