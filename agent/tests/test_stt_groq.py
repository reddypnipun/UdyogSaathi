"""Groq Whisper STT provider, tested offline with httpx.MockTransport (no key, no network)."""
from types import SimpleNamespace

import httpx
import pytest

from agent import stt


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_groq_sends_whisper_hi_and_returns_transcript(monkeypatch):
    monkeypatch.setenv("STT_API_KEY", "test-key")
    seen = {}

    def handler(req: httpx.Request):
        seen["url"] = str(req.url)
        seen["auth"] = req.headers["authorization"]
        seen["body"] = req.read()
        return httpx.Response(200, json={"text": "  SS 304 sheet 1,98,500 per ton  "})

    out = stt.transcribe_groq(b"AUDIOBYTES", "a.m4a", client=_client(handler))
    assert out == {"transcript": "SS 304 sheet 1,98,500 per ton", "language": "hi"}
    assert seen["url"] == stt.GROQ_URL
    assert seen["auth"] == "Bearer test-key"
    body = seen["body"]
    assert b"whisper-large-v3" in body and b'name="language"\r\n\r\nhi' in body
    assert b'filename="a.m4a"' in body and b"AUDIOBYTES" in body
    assert stt.GROQ_PROMPT.encode() in body  # default: language=hi + generic Hinglish prompt


def test_groq_language_none_and_prompt(monkeypatch):
    monkeypatch.setenv("STT_API_KEY", "k")
    bodies = []

    def handler(req):
        bodies.append(req.read())
        return httpx.Response(200, json={"text": "MS angle 84"})

    out = stt.transcribe_groq(b"x", client=_client(handler), language=None, prompt="Hinglish in Roman script")
    assert out["language"] == "auto"
    assert b'name="language"' not in bodies[0]
    assert b'name="prompt"\r\n\r\nHinglish in Roman script' in bodies[0]


def test_groq_prompt_has_no_digits():
    # Whisper copies the prompt; a number in it could appear in a transcript as if the speaker said it
    import re
    assert not re.search(r"\d", stt.GROQ_PROMPT)
    assert not re.search(r"[\u0966-\u096F]", stt.GROQ_PROMPT)  # Devanagari digits too


def test_groq_error_does_not_leak_key(monkeypatch):
    monkeypatch.setenv("STT_API_KEY", "secret-key-123")
    c = _client(lambda req: httpx.Response(401, json={"error": "invalid api key"}))
    with pytest.raises(RuntimeError) as e:
        stt.transcribe_groq(b"x", client=c)
    assert "401" in str(e.value) and "secret-key-123" not in str(e.value)


def test_groq_needs_key(monkeypatch):
    monkeypatch.delenv("STT_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="STT_API_KEY"):
        stt.transcribe_groq(b"x", client=_client(lambda r: httpx.Response(200, json={"text": "x"})))


def test_transcribe_raw_input_picks_groq_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("STT_PROVIDER", "groq")
    f = tmp_path / "note.ogg"
    f.write_bytes(b"OGG")
    calls = []
    monkeypatch.setattr(stt, "transcribe_groq", lambda audio, name: calls.append((audio, name)) or
                        {"transcript": "ok", "language": "hi"})
    raw = SimpleNamespace(media_id="m1", media_url=str(f))
    assert stt.transcribe_raw_input(raw, ctx=None) == {"transcript": "ok", "language": "hi"}
    assert calls == [(b"OGG", "note.ogg")]


@pytest.mark.parametrize("mime,name", [
    ("audio/ogg; codecs=opus", "wa_m1.ogg"), ("audio/mpeg", "wa_m1.mp3"), (None, "wa_m1.ogg")])
def test_load_audio_unpacks_whatsapp_download_tuple(monkeypatch, mime, name):
    """api.whatsapp.download_media returns (bytes, mime); the file name extension comes from the mime."""
    from api import whatsapp
    monkeypatch.setenv("STT_PROVIDER", "groq")
    monkeypatch.setattr(whatsapp, "download_media", lambda media_id: (b"OGGOPUS", mime), raising=False)
    calls = []
    monkeypatch.setattr(stt, "transcribe_groq", lambda audio, name: calls.append((audio, name)) or
                        {"transcript": "ok", "language": "hi"})
    raw = SimpleNamespace(media_id="wa_m1", media_url=None)
    assert stt.transcribe_raw_input(raw, ctx=None) == {"transcript": "ok", "language": "hi"}
    assert calls == [(b"OGGOPUS", name)]


def test_fake_provider_still_default(monkeypatch):
    monkeypatch.delenv("STT_PROVIDER", raising=False)
    out = stt.transcribe_raw_input(SimpleNamespace(media_id="demo_voice_sharma"), ctx=None)
    assert "84 rupaye" in out["transcript"]


def test_bakeoff_number_and_wer_scoring():
    from scripts.stt_bakeoff import numbers, numbers_ok, wer
    truth = "SS 304 sheet 1 lakh 98 hazaar 500 per ton, plus GST, delivered"
    assert numbers(truth) == [304, 198500]
    assert numbers_ok(truth, "SS 304 seat 1,98,500 per ton plus GST delivered") == (True, [])
    assert numbers("14 hazaar 500 per trip, 10 ton truck, waiting 1000 per din") == [14500, 10, 1000]
    assert wer("a b c d", "a x c d") == 0.25
    # Devanagari words stay whole: "दस्तन" (das-ton run together) is not read as the number 10
    from scripts.stt_bakeoff import tokens
    assert tokens("दस्तन ड्रक, 1000 पर दिन") == ["दस्तन", "ड्रक", "1000", "पर", "दिन"]
    assert numbers_ok("10 ton truck", "दस्तन ड्रक") == (False, [10])
