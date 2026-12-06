"""Speech-to-text for Hindi / Hinglish / English voice notes. OWNER: Pallavi.

Pluggable: STT_PROVIDER=fake|groq. 'fake' (default) reads canned transcripts and is what tests and the
offline demo use. 'groq' sends the audio to Groq's hosted Whisper (whisper-large-v3, language=hi);
the key comes from STT_API_KEY and is never logged.
"""
from __future__ import annotations

import os
from pathlib import Path

import httpx

GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MODEL = "whisper-large-v3"
GROQ_LANGUAGE = "hi"
# Whisper initial prompt: steers spelling toward Hinglish steel-trade words. It must never contain digits:
# Whisper copies prompt text, so a number in the prompt can turn up in a transcript as if it was said.
GROQ_PROMPT = "Hinglish steel rate message: MS sheet rupaye per ton, truck bhada, GST alag"


def transcribe_raw_input(raw, ctx) -> dict:
    provider = os.getenv("STT_PROVIDER", "fake")
    if provider == "fake":
        # Offline demo: transcripts live next to the fixtures, keyed by media_id
        from agent.evals.fixtures import FAKE_TRANSCRIPTS
        return {"transcript": FAKE_TRANSCRIPTS.get(getattr(raw, "media_id", ""), ""), "language": "hi-en"}
    if provider == "groq":
        audio, filename = _load_audio(raw)
        return transcribe_groq(audio, filename)
    raise NotImplementedError(f"STT provider '{provider}' is not wired (use fake or groq)")


# WhatsApp sends voice notes as "audio/ogg; codecs=opus". Groq picks the decoder from the file name.
MIME_EXT = {
    "audio/ogg": "ogg", "audio/opus": "opus", "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/mp4": "m4a",
    "audio/m4a": "m4a", "audio/x-m4a": "m4a", "audio/aac": "aac", "audio/amr": "amr", "audio/wav": "wav",
    "audio/x-wav": "wav", "audio/wave": "wav", "audio/webm": "webm", "audio/flac": "flac", "audio/x-flac": "flac",
}


def ext_for_mime(mime: str | None) -> str:
    """File extension for an audio mime type. Parameters (; codecs=opus) and case are ignored.
    Unknown or missing mime -> 'ogg', the format of a WhatsApp voice note."""
    base = (mime or "").split(";")[0].strip().lower()
    return MIME_EXT.get(base, "ogg")


def transcribe_bytes(audio: bytes, mime: str | None, *, media_id: str | None = None,
                     client: httpx.Client | None = None) -> dict:
    """Transcribe downloaded audio with the provider in STT_PROVIDER. Returns {"transcript", "language"}.

    'fake' never reads the audio: it returns the canned transcript for media_id ("" if there is none).
    'groq' sends the bytes to Groq Whisper as voice.<ext>, ext from the mime type. Raises on failure.
    """
    provider = os.getenv("STT_PROVIDER", "fake")
    if provider == "fake":
        from agent.evals.fixtures import FAKE_TRANSCRIPTS
        return {"transcript": FAKE_TRANSCRIPTS.get(media_id or "", ""), "language": "hi-en"}
    if provider == "groq":
        return transcribe_groq(audio, f"voice.{ext_for_mime(mime)}", client=client)
    raise NotImplementedError(f"STT provider '{provider}' is not wired (use fake or groq)")


def transcribe_groq(audio: bytes, filename: str = "voice.ogg", *, language: str | None = GROQ_LANGUAGE,
                    prompt: str | None = GROQ_PROMPT, client: httpx.Client | None = None, timeout: float = 60.0) -> dict:
    """Transcribe one audio file with Groq Whisper. Returns {"transcript", "language"}.

    Defaults are the bake-off winner (language=hi + GROQ_PROMPT). language=None lets Whisper detect it;
    prompt=None sends no prompt; `prompt` biases spelling/script (Whisper's initial prompt).
    `client` is injectable so tests can use httpx.MockTransport (no network, no key needed then).
    """
    key = os.getenv("STT_API_KEY")
    if not key:
        raise RuntimeError("STT_PROVIDER=groq needs STT_API_KEY")
    own = client is None
    client = client or httpx.Client(timeout=timeout)
    try:
        r = client.post(
            GROQ_URL,
            headers={"Authorization": f"Bearer {key}"},
            data=_form(language, prompt),
            files={"file": (filename, audio)},
        )
    finally:
        if own:
            client.close()
    if r.status_code != 200:
        # Body only, never the request headers (they carry the key)
        raise RuntimeError(f"Groq STT failed: HTTP {r.status_code}: {r.text[:300]}")
    return {"transcript": (r.json().get("text") or "").strip(), "language": language or "auto"}


def _form(language: str | None, prompt: str | None) -> dict:
    form = {"model": GROQ_MODEL, "temperature": "0", "response_format": "json"}
    if language:
        form["language"] = language
    if prompt:
        form["prompt"] = prompt
    return form


def _load_audio(raw) -> tuple[bytes, str]:
    """Audio bytes for a voice-note RawInput: a local file in media_url, or WhatsApp media by media_id."""
    url = getattr(raw, "media_url", None)
    if url and Path(url).is_file():
        p = Path(url)
        return p.read_bytes(), p.name
    media_id = getattr(raw, "media_id", None)
    from api import whatsapp
    download = getattr(whatsapp, "download_media", None)
    if media_id and download:
        audio, mime = download(media_id)  # api.whatsapp.download_media -> (bytes, mime_type)
        return audio, f"{media_id}.{ext_for_mime(mime)}"
    raise NotImplementedError("No audio to transcribe: api.whatsapp.download_media is not wired yet (Tarang)")
