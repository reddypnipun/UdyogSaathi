"""transcribe_voice on a real WhatsApp voice note: download -> STT -> transcript saved on the RawInput. OWNER: Pallavi.
Offline: api.whatsapp.download_media is faked with monkeypatch and Groq with httpx.MockTransport (no network, no key)."""
import json
from datetime import datetime

import httpx
import pytest

from agent import stt
from agent.llm import FakeLLM
from agent.loop import run_agent
from agent.registry import build_registry
from agent.store import InMemoryStore
from agent.tools.read_tools import TranscribeIn, transcribe_voice
from api import whatsapp
from shared.models import AgentEvent, Channel, EventKind, Party, PartyType, RawInput, StepType


class Ctx:
    def __init__(self, store):
        self.store = store


def store_with_voice(media_id="wa_media_1", text=None):
    s = InMemoryStore(parties=[Party(id="s1", name="Sharma Steel", type=PartyType.supplier, phone="910000000001")])
    s.raw["raw_1"] = RawInput(id="raw_1", party_id="s1", channel=Channel.voice, text=text, media_id=media_id,
                              received_at=datetime(2026, 12, 4, 10))
    return s


def fake_download(calls, audio=b"OGGOPUS", mime="audio/ogg; codecs=opus"):
    def download_media(media_id):
        calls.append(media_id)
        return audio, mime
    return download_media


def groq_mock(monkeypatch, handler):
    """Route stt.transcribe_groq through an httpx.MockTransport client."""
    monkeypatch.setenv("STT_PROVIDER", "groq")
    monkeypatch.setenv("STT_API_KEY", "test-key")
    real = stt.transcribe_groq
    monkeypatch.setattr(stt, "transcribe_groq", lambda audio, filename, client=None, **kw:
                        real(audio, filename, client=httpx.Client(transport=httpx.MockTransport(handler)), **kw))


# ---------------------------------------------------------------- stt.transcribe_bytes
@pytest.mark.parametrize("mime,ext", [
    ("audio/ogg; codecs=opus", "ogg"), ("AUDIO/MPEG", "mp3"), ("audio/mp4", "m4a"), ("audio/aac", "aac"),
    ("audio/amr", "amr"), ("audio/wav", "wav"), ("audio/webm", "webm"), (None, "ogg"), ("application/x-weird", "ogg")])
def test_ext_for_mime(mime, ext):
    assert stt.ext_for_mime(mime) == ext


def test_transcribe_bytes_groq_names_file_from_mime(monkeypatch):
    seen = {}

    def handler(req):
        seen["body"] = req.read()
        return httpx.Response(200, json={"text": " MS angle 84 kilo "})

    groq_mock(monkeypatch, handler)
    out = stt.transcribe_bytes(b"MP3BYTES", "audio/mpeg")
    assert out == {"transcript": "MS angle 84 kilo", "language": "hi"}
    assert b'filename="voice.mp3"' in seen["body"] and b"MP3BYTES" in seen["body"]


def test_transcribe_bytes_fake_uses_media_id(monkeypatch):
    monkeypatch.setenv("STT_PROVIDER", "fake")
    assert "84 rupaye" in stt.transcribe_bytes(b"", "audio/ogg", media_id="demo_voice_sharma")["transcript"]
    assert stt.transcribe_bytes(b"", "audio/ogg", media_id="unknown")["transcript"] == ""


def test_transcribe_bytes_unknown_provider(monkeypatch):
    monkeypatch.setenv("STT_PROVIDER", "nope")
    with pytest.raises(NotImplementedError):
        stt.transcribe_bytes(b"x", "audio/ogg")


# ---------------------------------------------------------------- transcribe_voice tool
def test_voice_note_is_downloaded_transcribed_and_saved(monkeypatch):
    calls = []
    monkeypatch.setattr(whatsapp, "download_media", fake_download(calls), raising=False)
    groq_mock(monkeypatch, lambda req: httpx.Response(200, json={"text": "MS angle 84 rupaye kilo, GST alag"}))
    s = store_with_voice()
    res = transcribe_voice(TranscribeIn(raw_input_id="raw_1"), Ctx(s))
    assert res.ok and res.data == {"transcript": "MS angle 84 rupaye kilo, GST alag", "language": "hi"}
    assert calls == ["wa_media_1"]
    assert s.get_raw_input("raw_1").text == "MS angle 84 rupaye kilo, GST alag"


def test_saves_through_store_save_raw_input_when_it_exists(monkeypatch):
    monkeypatch.setattr(whatsapp, "download_media", fake_download([]), raising=False)
    groq_mock(monkeypatch, lambda req: httpx.Response(200, json={"text": "ok ji"}))
    saved = []

    class SavingStore(InMemoryStore):
        def save_raw_input(self, raw):
            saved.append(raw.model_copy())

    s = SavingStore()
    s.raw["raw_1"] = store_with_voice().raw["raw_1"]
    assert transcribe_voice(TranscribeIn(raw_input_id="raw_1"), Ctx(s)).ok
    assert [r.text for r in saved] == ["ok ji"]


def test_existing_text_is_returned_without_download(monkeypatch):
    calls = []
    monkeypatch.setattr(whatsapp, "download_media", fake_download(calls), raising=False)
    res = transcribe_voice(TranscribeIn(raw_input_id="raw_1"), Ctx(store_with_voice(text="already here")))
    assert res.ok and res.data["transcript"] == "already here" and calls == []


def test_unknown_raw_input_and_no_media():
    res = transcribe_voice(TranscribeIn(raw_input_id="raw_404"), Ctx(InMemoryStore()))
    assert not res.ok and "not found" in res.error
    res = transcribe_voice(TranscribeIn(raw_input_id="raw_1"), Ctx(store_with_voice(media_id=None)))
    assert not res.ok and "no audio" in res.error


def test_download_failure_is_a_short_error(monkeypatch):
    def boom(media_id):
        raise httpx.ConnectError("graph.facebook.com unreachable")
    monkeypatch.setattr(whatsapp, "download_media", boom, raising=False)
    s = store_with_voice()
    res = transcribe_voice(TranscribeIn(raw_input_id="raw_1"), Ctx(s))
    assert not res.ok and res.error.startswith("could not download the voice note")
    assert s.get_raw_input("raw_1").text is None


def test_download_not_wired_is_a_short_error(monkeypatch):
    monkeypatch.delattr(whatsapp, "download_media", raising=False)
    res = transcribe_voice(TranscribeIn(raw_input_id="raw_1"), Ctx(store_with_voice()))
    assert not res.ok and "could not download" in res.error


def test_stt_failure_is_a_short_error_without_the_key(monkeypatch):
    monkeypatch.setattr(whatsapp, "download_media", fake_download([]), raising=False)
    groq_mock(monkeypatch, lambda req: httpx.Response(500, text="upstream down"))
    s = store_with_voice()
    res = transcribe_voice(TranscribeIn(raw_input_id="raw_1"), Ctx(s))
    assert not res.ok and res.error.startswith("speech-to-text failed")
    assert "test-key" not in res.error and s.get_raw_input("raw_1").text is None


def test_empty_transcript_is_not_saved(monkeypatch):
    monkeypatch.setattr(whatsapp, "download_media", fake_download([]), raising=False)
    groq_mock(monkeypatch, lambda req: httpx.Response(200, json={"text": "   "}))
    s = store_with_voice()
    res = transcribe_voice(TranscribeIn(raw_input_id="raw_1"), Ctx(s))
    assert not res.ok and "no speech" in res.error and s.get_raw_input("raw_1").text is None


# ---------------------------------------------------------------- through the agent loop with FakeLLM
def voice_event():
    return AgentEvent(id="ev1", kind=EventKind.inbound_message, party_id="s1", raw_input_id="raw_1",
                      created_at=datetime(2026, 12, 4, 10))


def tool_results(s, name):
    return [st for st in s.steps if st.type == StepType.tool_result and st.name == name]


def test_loop_transcribes_voice_note(monkeypatch):
    monkeypatch.setattr(whatsapp, "download_media", fake_download([]), raising=False)
    groq_mock(monkeypatch, lambda req: httpx.Response(200, json={"text": "MS angle 84 kilo"}))
    s = store_with_voice()
    llm = FakeLLM([{"tool": "transcribe_voice", "input": {"raw_input_id": "raw_1"}}, {"text": "transcribed"}])
    run_agent(voice_event(), s, llm, build_registry())
    assert s.get_raw_input("raw_1").text == "MS angle 84 kilo"
    assert "MS angle 84 kilo" in tool_results(s, "transcribe_voice")[0].summary
    # the model saw the transcript in the tool result
    sent = json.dumps(llm.calls[-1]["messages"], default=str)
    assert "MS angle 84 kilo" in sent


def test_loop_gets_error_when_download_fails(monkeypatch):
    def boom(media_id):
        raise RuntimeError("expired media id")
    monkeypatch.setattr(whatsapp, "download_media", boom, raising=False)
    s = store_with_voice()
    llm = FakeLLM([{"tool": "transcribe_voice", "input": {"raw_input_id": "raw_1"}},
                   {"tool": "notify_owner", "input": {"text": "Sharma's voice note could not be downloaded"}},
                   {"text": "told owner"}])
    run_agent(voice_event(), s, llm, build_registry())
    assert "could not download" in tool_results(s, "transcribe_voice")[0].summary
    assert '"is_error": true' in json.dumps(llm.calls[1]["messages"], default=str)
    assert s.get_raw_input("raw_1").text is None
    assert any("could not be downloaded" in m for m in s.owner_outbox)
