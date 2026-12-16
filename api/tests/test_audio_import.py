"""Assisted WhatsApp batch 4: POST /assisted/import-audio (api/assisted.py). OWNER: Tarang.

The real app, agent loop, tools and engine with a scripted FakeLLM, on InMemoryStore AND SqlStore. Speech-to-text is
the REAL provider function (agent.stt.transcribe_groq) replaced by a recorder, or the real function talking to a
mocked transport: no external API is ever called, and the fake canned-transcript provider must never be used.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import date, timedelta
from decimal import Decimal as D

import httpx
import pytest
from fastapi.testclient import TestClient

import api.deps
import api.main
from agent import guardrails, stt
from agent.evals import fixtures
from api import assisted, whatsapp
from engine.cost import cost_enquiry
from shared.models import (Basis, Channel, Enquiry, EventKind, FreightRate, GstMode, Party, PartyType, QuoteDraft,
                           Recipe, Settings, StepType, Unit)
from api.tests.test_assisted_import import (OWNER, BUYER_PHONE, LazyLLM, make_app, nothing_stored, rid, script,
                                            tool_result)

client = TestClient(api.main.app, base_url="http://127.0.0.1:8000")  # local: manual mode's request boundary
STT_KEY = "gsk-test-key-never-shown"
OGG = b"OggS\x00\x02" + bytes(range(256)) * 4  # an Ogg page header and some bytes: what a .opus voice note starts with
SAID = "Sharma ji bol rahe hain MS angle chaurasi rupaye kilo delivered, GST alag, paanch din tak"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k, v in {"WHATSAPP_DRY_RUN": "1", "ASSISTED_ENABLED": "1", "USE_FAKE_LLM": "1", "STT_PROVIDER": "groq",
                 "STT_API_KEY": STT_KEY, "OWNER_PHONE": OWNER, "WHATSAPP_APP_SECRET": ""}.items():
        monkeypatch.setenv(k, v)

    def no_network(self, request):
        raise AssertionError(f"real network call attempted to {request.url.host}")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)

    def fake_used(*a, **k):
        raise AssertionError("the fake speech-to-text provider must never be used for an audio import")
    monkeypatch.setattr(stt, "transcribe_bytes", fake_used)
    monkeypatch.setattr(stt, "transcribe_raw_input", fake_used)
    monkeypatch.setattr(fixtures, "FAKE_TRANSCRIPTS", _Untouchable())
    whatsapp._clear_transport_log()
    assisted._clear()
    yield
    assisted._clear()
    whatsapp._clear_transport_log()


class _Untouchable(dict):
    def get(self, *a, **k):
        raise AssertionError("canned transcripts must never be read for an audio import")

    __getitem__ = get


@pytest.fixture(params=["memory", "sql"])
def app(request, tmp_path, monkeypatch):
    a = make_app(request.param, tmp_path, monkeypatch)
    yield a
    a.close()


class Groq:
    """Stands in for agent.stt.transcribe_groq (the real provider function): records every call."""

    def __init__(self, result=SAID):
        self.calls: list[tuple[bytes, str]] = []
        self.result = result
        self.gate: threading.Event | None = None
        self.entered = threading.Event()

    def __call__(self, audio, filename="voice.ogg", **kw):
        self.calls.append((audio, filename))
        self.entered.set()
        if self.gate is not None:
            assert self.gate.wait(10)
        if isinstance(self.result, Exception):
            raise self.result
        return {"transcript": self.result, "language": "hi"}


@pytest.fixture
def groq(monkeypatch):
    g = Groq()
    monkeypatch.setattr(stt, "transcribe_groq", g)
    return g


def upload(party_id="s_sharma", audio=OGG, request_id=None, c=client, **kw):
    return c.post("/assisted/import-audio", params={"party_id": party_id, "request_id": request_id or rid()},
                  content=audio, headers={"Content-Type": "application/octet-stream"}, **kw)


def supplier_draft(**kw):
    return QuoteDraft(party_kind="supplier", material="MS angle", rate=D("84"), unit=Unit.kg,
                      gst_mode=GstMode.excluded, gst_pct=D("18"), basis=Basis.delivered,
                      valid_until=date.today() + timedelta(days=5), is_written=True, **kw)  # the model says written


def stage_script(monkeypatch, s, draft):
    extracted = lambda: tool_result(s, s.list_runs()[-1].id, "extract_quote")["data"]  # noqa: E731
    return script(monkeypatch, [{"tool": "extract_quote", "input": {"text": SAID, "party_kind": draft.party_kind}},
                                {"tool": "stage_rate", "input": {"draft": extracted}},
                                {"text": "Staged."}], extractions={"QuoteDraft": [draft]})


def no_side_effects(store, party_id="s_sharma"):
    return nothing_stored(store, party_id) and assisted._audio.entries == {} and whatsapp.transport_log() == []


# ================================================================ capability = the route's gate
@pytest.mark.parametrize("env_over,want", [
    ({}, True),
    ({"ASSISTED_ENABLED": "0"}, False),
    ({"WHATSAPP_DRY_RUN": "0"}, False),
    ({"STT_PROVIDER": "fake"}, False),
    ({"STT_PROVIDER": "openai"}, False),
    ({"STT_API_KEY": ""}, False),
    ({"STT_API_KEY": "   "}, False),
])
def test_capability_and_route_share_one_predicate(app, groq, monkeypatch, env_over, want):
    for k, v in env_over.items():
        monkeypatch.setenv(k, v)
    caps = client.get("/capabilities")
    assert caps.status_code == 200 and caps.json()["audio_import"] is want
    assert STT_KEY not in caps.text and caps.headers["cache-control"] == "no-store"
    script(monkeypatch, [{"text": "ok"}])
    r = upload()
    assert (r.status_code != 404) is want
    if not want:
        assert groq.calls == [] and no_side_effects(app.store)


def test_capabilities_make_no_provider_request(app, monkeypatch):
    monkeypatch.setattr(stt, "transcribe_groq", lambda *a, **k: (_ for _ in ()).throw(AssertionError("called")))
    assert client.get("/capabilities").json()["audio_import"] is True  # configured, not verified


def test_without_the_stt_key_text_import_still_works(app, groq, monkeypatch):
    monkeypatch.delenv("STT_API_KEY")
    script(monkeypatch, [{"text": "noted"}])
    r = client.post("/assisted/import", json={"party_id": "s_sharma", "text": "MS angle 84", "request_id": rid()})
    assert r.status_code == 200 and client.get("/capabilities").json()["audio_import"] is False
    assert upload().status_code == 404 and groq.calls == []


# ================================================================ success: genuine transcription, spoken provenance
def test_voice_note_is_transcribed_and_stages_a_spoken_unconfirmed_rate(app, groq, monkeypatch):
    s = app.store
    llms = stage_script(monkeypatch, s, supplier_draft())
    r = upload("s_sharma", OGG)
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"raw_input_id", "run_id", "status", "replayed", "transcript"}
    assert body["transcript"] == SAID and body["replayed"] is False and body["status"] == "done"
    assert groq.calls == [(OGG, "voice.ogg")]  # the exact uploaded bytes reached the real provider function

    peer = app.peer()
    raw = peer.get_raw_input(body["raw_input_id"])
    assert (raw.channel, raw.party_id, raw.text, raw.media_id, raw.media_url) == (
        Channel.manual_voice, "s_sharma", SAID, None, None)  # transcript kept; no audio, path or media id stored
    # spoken: the extract model said written, the channel decides (never a written quotation)
    assert tool_result(peer, body["run_id"], "extract_quote")["data"]["is_written"] is False
    (staged,) = [x for x in peer.rates_for("MS angle", include_unconfirmed=True) if not x.confirmed_by_owner]
    assert staged.raw_input_id == raw.id and staged.is_firm is False
    assert staged.id not in [x.id for x in peer.rates_for("MS angle")]  # G12: unused until the owner confirms
    assert llms[0].calls[0]["tools"] == guardrails.allowed_tools("inbound_message", "supplier")
    log = whatsapp.transport_log()
    assert log and all(e["status"] == "dry_run" and e["to"] == whatsapp.mask_phone(OWNER) for e in log)
    assert any(f"confirm_rate:{staged.id}" in e["button_ids"] for e in log)


def test_the_event_is_an_inbound_message_from_the_chosen_party_never_the_owner(app, groq, monkeypatch):
    got = []
    monkeypatch.setattr(api.deps, "process_event",
                        lambda ev: got.append(ev) or type("R", (), {"id": "run_x", "status": "done"})())
    r = upload("b_auto")
    assert r.status_code == 200
    (ev,) = got
    assert ev.kind == EventKind.inbound_message and ev.party_id == "b_auto" and ev.text == SAID


def test_a_confirmed_voice_rate_stays_non_firm_and_keeps_the_volatile_buffer(app, groq, monkeypatch):
    """Owner confirmation says the transcript was read right; it never makes a spoken rate a written commitment."""
    s = app.store
    stage_script(monkeypatch, s, supplier_draft())
    assert upload("s_sharma").status_code == 200
    (staged,) = [x for x in s.rates_for("MS angle", include_unconfirmed=True) if not x.confirmed_by_owner]
    assert client.post(f"/rates/{staged.id}/confirm").status_code == 200
    rate = app.peer().get_rate(staged.id)
    assert rate.confirmed_by_owner and rate.is_firm is False and rate.is_volatile
    assert rate.id in [x.id for x in app.peer().rates_for("MS angle")]  # now usable in costing ...
    recipe = Recipe(product="steel bracket", material="MS angle", kg_per_piece=D("0.8"),
                    conversion_cost_per_piece=D("32"))
    enq = Enquiry(id="enq_v", buyer_id="b_auto", product="steel bracket", qty=500, created_at=staged.quoted_on)
    res = cost_enquiry(enq, [rate], [], recipe, Settings(), date.today())
    steel = res.breakdown[0]
    assert steel.buffer_pct == Settings().buffer_volatile > 0 and res.worst_cost > res.expected_cost  # ... buffered


def test_the_same_quote_imported_as_text_is_firm_for_contrast(app, groq, monkeypatch):
    s = app.store
    stage_script(monkeypatch, s, supplier_draft())
    r = client.post("/assisted/import", json={"party_id": "s_sharma", "text": SAID, "request_id": rid()})
    assert r.status_code == 200
    (staged,) = [x for x in s.rates_for("MS angle", include_unconfirmed=True) if not x.confirmed_by_owner]
    assert staged.is_firm is True and groq.calls == []


def test_a_confirmed_voice_freight_rate_stays_verbal_and_keeps_the_freight_buffer(app, groq, monkeypatch):
    s = app.store
    draft = QuoteDraft(party_kind="transporter", rate=D("1800"), unit=Unit.trip, route_from="Mandi", route_to="Unit",
                       truck_capacity_kg=D("1000"), loading_charge=D("200"),
                       valid_until=date.today() + timedelta(days=10), is_written=True)
    stage_script(monkeypatch, s, draft)
    assert upload("t_b").status_code == 200
    (staged,) = [f for f in s.freight_rates(include_unconfirmed=True) if not f.confirmed_by_owner]
    assert staged.is_verbal is True
    assert client.post(f"/rates/{staged.id}/confirm").status_code == 200
    fr = app.peer().get_rate(staged.id)
    assert isinstance(fr, FreightRate) and fr.confirmed_by_owner and fr.is_verbal is True
    recipe = Recipe(product="steel bracket", material="MS angle", kg_per_piece=D("0.8"),
                    conversion_cost_per_piece=D("32"))
    firm_steel = [r.model_copy(update={"is_firm": True, "basis": Basis.ex_works, "freight_per_kg": None,
                                       "valid_until": date.today() + timedelta(days=5)})
                  for r in s.rates_for("MS angle")][:1]
    enq = Enquiry(id="enq_f", buyer_id="b_auto", product="steel bracket", qty=500, created_at=fr.quoted_on)
    res = cost_enquiry(enq, firm_steel, [fr], recipe, Settings(workshop_city="Unit"), date.today(),
                       supplier_cities={firm_steel[0].party_id: "Mandi"})
    freight = next(c for c in res.breakdown if c.label == "inbound freight")
    assert res.best_transporter_id == "t_b" and freight.buffer_pct == Settings().buffer_verbal_freight > 0


# ================================================================ formats from the content, canonical file names
@pytest.mark.parametrize("head,ext", [
    (b"OggS\x00\x02", "ogg"),  # WhatsApp .opus / .ogg
    (b"\x00\x00\x00\x20ftypM4A ", "m4a"),
    (b"ID3\x04\x00", "mp3"),
    (b"\xff\xfb\x90\x00", "mp3"),
    (b"RIFF\x24\x00\x00\x00WAVEfmt ", "wav"),
    (b"\x1a\x45\xdf\xa3\x01\x00", "webm"),
])
def test_format_comes_from_the_content_and_the_provider_gets_a_canonical_name(app, groq, monkeypatch, head, ext):
    script(monkeypatch, [{"text": "noted"}])
    audio = head + bytes(64)
    r = client.post("/assisted/import-audio", params={"party_id": "s_sharma", "request_id": rid()}, content=audio,
                    headers={"Content-Type": "audio/ogg", "X-Filename": "../../evil.exe"})
    assert r.status_code == 200, r.text
    assert groq.calls == [(audio, f"voice.{ext}")]


def test_supported_formats_list_matches_the_detector():
    assert assisted.AUDIO_FORMATS == ("ogg", "m4a", "mp3", "wav", "webm")


@pytest.mark.parametrize("audio", [
    b"#!AMR\n" + bytes(32),  # WhatsApp AMR: needs FFmpeg, not supported
    b"\xff\xf1\x50\x80" + bytes(32),  # raw AAC (ADTS)
    b"fLaC" + bytes(32),
    b"MZ\x90\x00" + bytes(32),  # a Windows executable
    b"%PDF-1.7" + bytes(32),
    b"hello, this is text",
    b"Ogg",  # too short to be anything
], ids=["amr", "aac", "flac", "exe", "pdf", "text", "short"])
def test_unsupported_content_is_refused_whatever_it_claims_to_be(app, groq, monkeypatch, audio):
    script(monkeypatch, [{"text": "x"}])
    r = client.post("/assisted/import-audio", params={"party_id": "s_sharma", "request_id": rid()}, content=audio,
                    headers={"Content-Type": "audio/ogg"})
    assert r.status_code == 415 and "not a supported audio file" in r.json()["detail"]
    assert groq.calls == [] and no_side_effects(app.store)


def test_empty_audio_is_refused(app, groq):
    r = upload(audio=b"")
    assert r.status_code == 422 and "empty" in r.json()["detail"]
    assert groq.calls == [] and no_side_effects(app.store)


def test_oversized_audio_is_refused_by_its_declared_length(app, groq, monkeypatch):
    monkeypatch.setattr(assisted, "AUDIO_MAX_BYTES", 1024)
    r = upload(audio=OGG + bytes(2000))
    assert r.status_code == 413 and groq.calls == [] and no_side_effects(app.store)


def test_oversized_audio_is_refused_while_streaming_without_a_length(app, groq, monkeypatch):
    monkeypatch.setattr(assisted, "AUDIO_MAX_BYTES", 1024)
    sent = []

    def chunks():  # no Content-Length: chunked transfer
        for _ in range(50):
            sent.append(1)
            yield OGG[:200]
    r = client.post("/assisted/import-audio", params={"party_id": "s_sharma", "request_id": rid()}, content=chunks())
    assert r.status_code == 413 and groq.calls == [] and no_side_effects(app.store)


def test_the_real_limit_is_whatsapps_16_mib():
    assert assisted.AUDIO_MAX_BYTES == whatsapp.MAX_MEDIA_BYTES == 16 * 1024 * 1024


# ================================================================ sender: party book only, never the owner
def test_unknown_party_is_refused(app, groq):
    r = upload("nobody")
    assert r.status_code == 404 and groq.calls == [] and no_side_effects(app.store, "nobody")


@pytest.mark.parametrize("kind", ["memory", "sql"])
def test_a_party_with_the_owner_number_cannot_be_the_sender(kind, tmp_path, monkeypatch, groq):
    a = make_app(kind, tmp_path, monkeypatch, owner=BUYER_PHONE)
    try:
        script(monkeypatch, [{"tool": "notify_owner", "input": {"text": "x"}}])
        r = upload("b_auto")
        assert r.status_code == 422 and "owner" in r.json()["detail"]
        assert groq.calls == [] and no_side_effects(a.store, "b_auto")
    finally:
        a.close()


def test_a_party_of_type_owner_cannot_be_the_sender(tmp_path, monkeypatch, groq):
    a = make_app("memory", tmp_path, monkeypatch)
    a.store.parties["o_me"] = Party(id="o_me", name="Owner", type=PartyType.owner, phone="910000000077")
    r = upload("o_me")
    assert r.status_code == 422 and groq.calls == [] and no_side_effects(a.store, "o_me")


@pytest.mark.parametrize("params", [
    {"party_id": "s_sharma", "request_id": "not-a-uuid"},
    {"party_id": "s_sharma"},
    {"request_id": "550e8400-e29b-41d4-a716-446655440000"},
    {"party_id": "../etc/passwd", "request_id": "550e8400-e29b-41d4-a716-446655440000"},
    {"party_id": "s_sharma", "request_id": "550e8400-e29b-41d4-a716-44665544000g"},
])
def test_bad_parameters_are_refused(app, groq, params):
    r = client.post("/assisted/import-audio", params=params, content=OGG)
    assert r.status_code == 422 and groq.calls == [] and no_side_effects(app.store)


def test_no_owner_message_can_ever_come_from_an_audio_import(app, groq, monkeypatch):
    """No parameter can name the owner: the only identity is a party id checked against the party book."""
    got = []
    monkeypatch.setattr(api.deps, "process_event",
                        lambda ev: got.append(ev) or type("R", (), {"id": "run_x", "status": "done"})())
    for pid in ("s_sharma", "t_b", "b_auto"):
        assert upload(pid).status_code == 200
    assert {ev.kind for ev in got} == {EventKind.inbound_message}


# ================================================================ STT failures: nothing stored, no run, retryable
@pytest.mark.parametrize("result,status,detail", [
    (RuntimeError(f"Groq STT failed: HTTP 401: invalid key {STT_KEY}"), 502, assisted.STT_FAILED_DETAIL),
    (httpx.ConnectTimeout("timed out"), 502, assisted.STT_FAILED_DETAIL),
    ("", 422, assisted.NO_SPEECH_DETAIL),
    ("   \n ", 422, assisted.NO_SPEECH_DETAIL),
    ("x" * (assisted.TEXT_MAX + 1), 422, assisted.LONG_TRANSCRIPT_DETAIL),
], ids=["provider-error", "timeout", "empty", "blank", "too-long"])
def test_failed_or_empty_transcription_stores_nothing_and_the_same_id_can_retry(app, groq, monkeypatch, caplog,
                                                                                result, status, detail):
    groq.result = result
    llms = script(monkeypatch, [{"text": "noted"}], [{"text": "noted"}])
    request_id = rid()
    r = upload("s_sharma", request_id=request_id)
    assert r.status_code == status and r.json()["detail"] == detail
    assert STT_KEY not in r.text and "invalid key" not in r.text and STT_KEY not in caplog.text
    assert no_side_effects(app.store) and llms == []  # no agent run, no business record, claim released
    groq.result = SAID
    again = upload("s_sharma", request_id=request_id)
    assert again.status_code == 200 and again.json()["replayed"] is False and len(groq.calls) == 2


@pytest.mark.parametrize("detail", [assisted.STT_FAILED_DETAIL, assisted.NO_SPEECH_DETAIL,
                                    assisted.LONG_TRANSCRIPT_DETAIL])
def test_audio_failure_guidance_never_suggests_retyping_a_spoken_quote_as_text(detail):
    """A spoken quote retyped through the text import would be read as a firm WRITTEN quote and lose its buffer."""
    lowered = detail.lower()
    assert "import what was said" not in lowered and "as text if" not in lowered
    assert "listen to the voice note" not in lowered


def test_no_speech_guidance_points_to_a_clearer_recording_or_a_genuine_written_quote():
    lowered = assisted.NO_SPEECH_DETAIL.lower()
    assert "clearer recording" in lowered and "written quotation" in lowered and "supplier" in lowered


def test_the_real_provider_function_gets_the_bytes_and_a_canonical_name(app, monkeypatch):
    """agent.stt.transcribe_groq itself, with Groq replaced at the transport: multilingual settings kept."""
    seen = []

    def groq_api(self, request):
        assert request.url.host == "api.groq.com"
        seen.append(request.read())
        return httpx.Response(200, json={"text": f"  {SAID}  "})
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", groq_api)
    script(monkeypatch, [{"text": "noted"}])
    r = upload("s_sharma", OGG)
    assert r.status_code == 200 and r.json()["transcript"] == SAID
    (body,) = seen
    assert b'filename="voice.ogg"' in body and OGG in body
    assert b'name="language"\r\n\r\nhi' in body and stt.GROQ_PROMPT.encode() in body and stt.GROQ_MODEL.encode() in body


def test_a_provider_error_body_never_reaches_the_client(app, monkeypatch):
    def groq_api(self, request):
        return httpx.Response(401, text=f"Invalid API Key {STT_KEY} for org secret-org")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", groq_api)
    script(monkeypatch, [{"text": "noted"}])
    r = upload("s_sharma")
    assert r.status_code == 502 and r.json()["detail"] == assisted.STT_FAILED_DETAIL
    assert "secret-org" not in r.text and STT_KEY not in r.text and no_side_effects(app.store)


def test_agent_unavailable_claims_and_transcribes_nothing(app, groq, monkeypatch):
    monkeypatch.setenv("USE_FAKE_LLM", "0")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    api.deps._real_llm.cache_clear()
    r = upload()
    assert r.status_code == 503 and groq.calls == [] and no_side_effects(app.store)


# ================================================================ idempotency
def test_a_replay_returns_the_same_transcript_and_run_without_transcribing_again(app, groq, monkeypatch):
    script(monkeypatch, [{"text": "noted"}])
    request_id = rid()
    first = upload("s_sharma", request_id=request_id).json()
    second = upload("s_sharma", request_id=request_id)
    assert second.status_code == 200
    assert second.json() == first | {"replayed": True}
    assert len(groq.calls) == 1 and len(app.store.list_runs()) == 1


def test_the_id_is_bound_to_the_sender_and_the_audio_content(app, groq, monkeypatch):
    script(monkeypatch, [{"text": "noted"}], [{"text": "noted"}])
    request_id = rid()
    assert upload("s_sharma", OGG, request_id).status_code == 200
    other_audio = upload("s_sharma", OGG + b"\x01", request_id)
    other_party = upload("b_auto", OGG, request_id)
    for r in (other_audio, other_party):
        assert r.status_code == 409 and r.json()["detail"] == assisted.AUDIO_CONFLICT_DETAIL
    assert len(groq.calls) == 1 and len(app.store.list_runs()) == 1
    assert upload("s_sharma", OGG).status_code == 200  # the same audio under a new id is a new import
    assert len(groq.calls) == 2 and len(app.store.list_runs()) == 2


def test_the_audio_namespace_is_separate_from_text_imports(app, groq, monkeypatch):
    script(monkeypatch, [{"text": "noted"}], [{"text": "noted"}])
    request_id = rid()
    assert client.post("/assisted/import", json={"party_id": "s_sharma", "text": "MS angle 84",
                                                 "request_id": request_id}).status_code == 200
    assert upload("s_sharma", request_id=request_id).status_code == 200


def test_a_concurrent_duplicate_is_refused_without_transcribing_again(app, groq, monkeypatch):
    script(monkeypatch, [{"text": "noted"}])
    groq.gate = threading.Event()
    request_id, out = rid(), {}
    t = threading.Thread(target=lambda: out.update(r=upload("s_sharma", request_id=request_id)))
    t.start()
    assert groq.entered.wait(10)
    dup = upload("s_sharma", request_id=request_id)
    assert dup.status_code == 409 and dup.json()["detail"] == assisted.AUDIO_IN_PROGRESS_DETAIL
    groq.gate.set()
    t.join(10)
    assert out["r"].status_code == 200 and len(groq.calls) == 1 and len(app.store.list_runs()) == 1


def test_transcription_does_not_block_the_server(app, groq, monkeypatch):
    """One event loop (a shared TestClient portal): while a transcription waits, polling still answers."""
    script(monkeypatch, [{"text": "noted"}])
    groq.gate = threading.Event()
    with TestClient(api.main.app, base_url="http://127.0.0.1:8000") as c:
        out = {}
        t = threading.Thread(target=lambda: out.update(r=upload("s_sharma", c=c)))
        t.start()
        assert groq.entered.wait(10)
        start = time.monotonic()
        caps = c.get("/capabilities")
        assert caps.status_code == 200 and not groq.gate.is_set() and time.monotonic() - start < 5
        groq.gate.set()
        t.join(10)
    assert out["r"].status_code == 200


def test_a_failure_after_transcription_is_never_retried_or_retranscribed(app, groq, monkeypatch):
    def boom(ev):
        raise RuntimeError("store went away")
    monkeypatch.setattr(api.deps, "process_event", boom)
    request_id = rid()
    r = upload("s_sharma", request_id=request_id)
    assert r.status_code == 500 and r.json()["detail"] == assisted.AUDIO_FAILED_DETAIL
    assert "store went away" not in r.text
    again = upload("s_sharma", request_id=request_id)
    assert again.status_code == 409 and again.json()["detail"] == assisted.AUDIO_FAILED_DETAIL
    assert len(groq.calls) == 1
    detail = assisted.AUDIO_FAILED_DETAIL.lower()
    assert "check agent activity" in detail and "before deciding" in detail
    # the transcript was stored before the failure: honest about what may exist
    (raw,) = app.store.recent_messages("s_sharma")
    assert raw.channel == Channel.manual_voice and raw.text == SAID


@pytest.mark.parametrize("status", ["error", "budget_exceeded"])
def test_a_run_that_ended_in_error_is_reported_as_such_not_as_success(app, groq, monkeypatch, status):
    monkeypatch.setattr(api.deps, "process_event",
                        lambda ev: type("R", (), {"id": "run_e", "status": status})())
    request_id = rid()
    r = upload("s_sharma", request_id=request_id)
    assert r.status_code == 200 and r.json()["status"] == status and r.json()["run_id"] == "run_e"
    again = upload("s_sharma", request_id=request_id)  # its outcome is remembered, not re-run or re-transcribed
    assert again.json()["status"] == status and again.json()["replayed"] is True and len(groq.calls) == 1


# ================================================================ compatibility and persistence
def test_owner_instruction_still_works_with_audio_import_on(app, groq, monkeypatch):
    monkeypatch.setenv("WHATSAPP_OUTBOUND_MODE", "manual")
    script(monkeypatch, [{"text": "ok"}])
    caps = client.get("/capabilities").json()
    assert caps["owner_instructions"] and caps["audio_import"] and caps["assisted_import"]
    r = client.post("/owner/instruction", json={"text": "kya haal hai", "request_id": rid()})
    assert r.status_code == 200
    assert app.store.get_raw_input(r.json()["raw_input_id"]).channel == Channel.dashboard and groq.calls == []


def test_simulation_still_uses_the_demo_path_when_it_is_on(app, monkeypatch):
    """--live / --offline keep fake STT and simulation; audio import is then off (no real provider configured)."""
    monkeypatch.setenv("STT_PROVIDER", "fake")
    monkeypatch.setenv("SIMULATE_ENABLED", "1")
    monkeypatch.setattr(fixtures, "FAKE_TRANSCRIPTS", {"demo_voice_x": "MS angle 84"})
    got = []
    monkeypatch.setattr(api.deps, "process_event",
                        lambda ev: got.append(ev) or type("R", (), {"id": "run_s", "status": "done"})())
    assert client.get("/capabilities").json()["audio_import"] is False
    r = client.post("/simulate/message", json={"from_phone": "910000000011", "text": None, "media_id": "demo_voice_x"})
    assert r.status_code == 200
    raw = app.store.get_raw_input(r.json()["raw_input_id"])
    assert raw.channel == Channel.voice and raw.text == "MS angle 84"


def test_manual_voice_round_trips_through_both_stores(app):
    from datetime import datetime
    from shared.models import RawInput
    app.store.save_raw_input(RawInput(id="raw_mv", party_id="s_sharma", channel=Channel.manual_voice, text=SAID,
                                      received_at=datetime(2026, 12, 12, 10)))
    got = app.peer().get_raw_input("raw_mv")
    assert got.channel == Channel.manual_voice and got.text == SAID and got.media_id is None


def test_audio_bytes_are_never_kept(app, groq, monkeypatch):
    script(monkeypatch, [{"text": "noted"}])
    request_id = rid()
    assert upload("s_sharma", request_id=request_id).status_code == 200
    (entry,) = assisted._audio.entries.values()
    kept = json.dumps(entry.response) + entry.fingerprint
    assert "OggS" not in kept and len(entry.fingerprint) == 64
