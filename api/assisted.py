"""Assisted WhatsApp, inbound text (batch 1), owner instructions (batch 3) and voice notes (batch 4). OWNER: Tarang.

POST /assisted/import    {party_id, text, request_id}  ->  {raw_input_id, run_id, status, replayed}
POST /owner/instruction  {text, request_id}            ->  {raw_input_id, run_id, status, replayed}
POST /assisted/import-audio?party_id&request_id  (raw audio body)  ->  {..., transcript}
(the second: see owner_instruction; the third: see the voice-note section; each its own request_id namespace)

The owner copies a written message from their own WhatsApp, picks its sender from the party book and pastes it.
It then takes the same path as a WhatsApp message (whatsapp.run_inbound -> deps.process_event): stored once as a
RawInput with channel manual_text, then one inbound_message agent run from that party. Nothing new is trusted:
- The sender must be a supplier, transporter or buyer in the party book. Never the owner: a party of type owner, or
  one whose phone is the configured OWNER_PHONE, is refused, so an import can never become an owner_message (which
  would offer the owner's tools to outside text). The run gets that party's G1 tool list.
- The text is kept exactly as pasted and is untrusted (G10 wrapping, injection notice, G15 role isolation).
- Same-day written messages only: received_at and the event time are the import time (no original timestamp is
  claimed); manual_text counts as written (read_tools.is_written). No audio, photos or pasted voice transcripts.

Gate: 404 unless ASSISTED_ENABLED=1 AND WhatsApp dry run (WHATSAPP_DRY_RUN not "0"), so an import can never cause a
real WhatsApp send in this batch. The flag is NOT authentication: the API has no login; keep it on localhost.

Idempotency (request_id, a UUID chosen by the client per submission). Process-local, bounded, thread-safe:
- New id: the agent must be available first (503: nothing stored, nothing claimed, the same id may be retried);
  then the id is claimed atomically and the message processed once.
- Same id, same sender and text: while processing -> 409; done -> the stored response again (replayed: true), no
  new run; failed after it was claimed -> 409, never processed again (it may already have had effects).
- Same id, different sender or text -> 409, nothing processed. Identical text under another id is a new import.
- At most IDEMPOTENCY_CAPACITY ids. When full, the oldest finished (done or failed) id is forgotten; an id still
  processing is never forgotten. If every id is still processing -> 503, nothing stored or claimed.
Limits: lost on restart and not shared between processes (run ONE worker, as the demo launcher does); a forgotten
or pre-restart id is treated as new. Only a hash of sender and text is kept, never the text.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, field_validator

from api import whatsapp
from api.workspace_context import refuse_in_hosted
from shared.models import Channel, PartyType

log = logging.getLogger(__name__)
router = APIRouter()

TEXT_MAX = 4096  # the application's input bound for one imported message
PARTY_ID_MAX = 64
IDEMPOTENCY_CAPACITY = 1000
SENDER_TYPES = (PartyType.supplier, PartyType.transporter, PartyType.buyer)
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

FAILED_DETAIL = ("This import was accepted but failed while it was processed. The agent may already have stored "
                 "the message or done part of the work, so it will not be processed again automatically. Check "
                 "Agent activity, the rate book, enquiries and approvals for this message before deciding whether "
                 "another import is needed.")
IN_PROGRESS_DETAIL = ("This import is still being processed. Wait for it and check Agent activity; do not import "
                      "the same message again.")
CONFLICT_DETAIL = ("This request_id was already used for a different sender or message. Nothing was processed. "
                   "Each new import needs its own request_id.")
FULL_DETAIL = "Too many imports are being processed right now. Nothing was stored; try again shortly."


def _not_blank(v: str) -> str:
    if not v.strip():
        raise ValueError("must not be empty or only whitespace")
    return v  # not stripped: the stored text is exactly what was pasted or typed


def _uuid(v: str) -> str:
    if not _UUID_RE.fullmatch(v):
        raise ValueError("must be a UUID like 550e8400-e29b-41d4-a716-446655440000")
    return v.lower()


class ImportIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    party_id: str = Field(min_length=1, max_length=PARTY_ID_MAX, pattern=r"^[A-Za-z0-9_-]+$")
    text: str = Field(min_length=1, max_length=TEXT_MAX)  # kept exactly as pasted
    request_id: str = Field(min_length=36, max_length=36)

    _text_ok = field_validator("text")(_not_blank)
    _id_ok = field_validator("request_id")(_uuid)


def assisted_enabled() -> bool:
    return os.getenv("ASSISTED_ENABLED") == "1" and whatsapp.is_dry_run()


def _require_assisted() -> None:
    """404 unless assisted mode is enabled with dry run. A disabled route answers 404 to well-formed JSON, even if
    its fields are invalid; a body that is not valid JSON may still be refused by FastAPI first (422). Either way
    nothing is stored or claimed. Hosted mode (Batch 5.3b): refused first (process-wide idempotency tables, agent
    runs and provider calls are not workspace-scoped yet)."""
    refuse_in_hosted("assisted import")
    if not assisted_enabled():
        raise HTTPException(404)


# ---------------------------------------------------------------- idempotency tables
@dataclass
class _Entry:
    fingerprint: str
    state: str  # "in_progress" | "done" | "failed"
    response: dict | None = None


class _Table:
    """One request_id namespace: bounded, thread-safe, process-local."""

    def __init__(self):
        self.entries: OrderedDict[str, _Entry] = OrderedDict()
        self.lock = threading.Lock()


_imports, _instructions, _audio = _Table(), _Table(), _Table()  # separate namespaces: an id means nothing elsewhere
_entries, _lock = _imports.entries, _imports.lock  # the import table (batch 1 names)


def _fingerprint(party_id: str, text: str) -> str:
    return hashlib.sha256(f"{party_id}\x00{text}".encode("utf-8", "surrogatepass")).hexdigest()


def _seen(request_id: str, fingerprint: str, t: _Table = _imports) -> tuple[str, dict | None] | None:
    """What an already-known id means for this request, or None if the id is not known. Caller holds t.lock."""
    e = t.entries.get(request_id)
    if e is None:
        return None
    if e.fingerprint != fingerprint:
        return "conflict", None
    return e.state, (dict(e.response) if e.response is not None else None)


def _lookup(request_id: str, fingerprint: str, t: _Table = _imports):
    with t.lock:
        return _seen(request_id, fingerprint, t)


def _claim(request_id: str, fingerprint: str, t: _Table = _imports) -> tuple[str, dict | None]:
    """Atomic check-and-claim: ("claimed", None), the known id's outcome (as _seen), or ("full", None)."""
    with t.lock:
        known = _seen(request_id, fingerprint, t)
        if known is not None:
            return known
        if len(t.entries) >= IDEMPOTENCY_CAPACITY:
            oldest_finished = next((k for k, e in t.entries.items() if e.state != "in_progress"), None)
            if oldest_finished is None:
                return "full", None
            del t.entries[oldest_finished]
        t.entries[request_id] = _Entry(fingerprint, "in_progress")
        return "claimed", None


def _finish(request_id: str, state: str, response: dict | None = None, t: _Table = _imports) -> None:
    with t.lock:
        e = t.entries.get(request_id)
        if e is not None and e.state == "in_progress":  # an in-progress entry is never evicted
            e.state, e.response = state, response


def _release(request_id: str, t: _Table) -> None:
    """Forget a claim that did nothing yet (no agent run, nothing stored), so the same id may be retried."""
    with t.lock:
        e = t.entries.get(request_id)
        if e is not None and e.state == "in_progress":
            del t.entries[request_id]


def _clear() -> None:
    """Tests only."""
    for t in (_imports, _instructions, _audio):
        with t.lock:
            t.entries.clear()


_IMPORT_DETAILS = {"in_progress": (409, IN_PROGRESS_DETAIL), "failed": (409, FAILED_DETAIL),
                   "conflict": (409, CONFLICT_DETAIL), "full": (503, FULL_DETAIL)}


def _answer(outcome: str, response: dict | None, details: dict = _IMPORT_DETAILS) -> dict:
    if outcome == "done":
        return response | {"replayed": True}
    raise HTTPException(*details[outcome])


def _run_once(t: _Table, request_id: str, fp: str, details: dict, what: str, run) -> dict:
    """Idempotent processing of one request: replay / 409 / 503 for a known id, else claim, run(), remember."""
    from api.deps import require_agent
    known = _lookup(request_id, fp, t)
    if known is not None:
        return _answer(*known, details)
    require_agent()  # 503 before anything is stored or claimed: the same request_id can be retried later
    outcome, response = _claim(request_id, fp, t)
    if outcome != "claimed":
        return _answer(outcome, response, details)  # another request claimed it meanwhile (or the table is full)
    try:
        out = run()
    except Exception as e:  # noqa: BLE001 - may have stored or done part of the work: never retried
        _finish(request_id, "failed", t=t)
        log.error("%s %s failed after it was claimed (%s)", what, request_id, type(e).__name__)
        raise HTTPException(500, details["failed"][1]) from None
    _finish(request_id, "done", dict(out), t=t)
    return out | {"replayed": False}


# ---------------------------------------------------------------- route
def _sender(s, party_id: str):
    """The imported message's sender: a supplier, transporter or buyer from the party book, never the owner."""
    party = s.get_party(party_id)
    if party is None:
        raise HTTPException(404, f"unknown party {party_id!r}: pick the sender from the party book")
    if party.type not in SENDER_TYPES:
        raise HTTPException(422, f"party {party.id!r} is a {party.type.value}; only a supplier, transporter or "
                                 "buyer can be the sender of an imported message")
    if whatsapp._is_owner(party.phone, s):
        raise HTTPException(422, f"party {party.id!r} has the owner's number; an imported message can never come "
                                 "from the owner")
    return party


@router.post("/assisted/import", dependencies=[Depends(_require_assisted)])
def assisted_import(body: ImportIn):
    from api.deps import get_store
    s = get_store()
    party = _sender(s, body.party_id)
    return _run_once(_imports, body.request_id, _fingerprint(party.id, body.text), _IMPORT_DETAILS,
                     f"assisted import from {party.id}",
                     lambda: whatsapp.run_inbound(s, party_id=party.id, owner=False, text=body.text, media_id=None,
                                                  channel=Channel.manual_text))


# ---------------------------------------------------------------- owner instructions (batch 3)
INSTRUCTION_FAILED_DETAIL = ("This instruction was accepted but failed while the agent worked on it. It may already "
                             "have done part of the work, so it will not be run again automatically. Check Agent "
                             "activity, enquiries and approvals before giving it again.")
INSTRUCTION_IN_PROGRESS_DETAIL = ("This instruction is still being worked on. Wait for it and check Agent activity; "
                                  "do not send it again.")
INSTRUCTION_CONFLICT_DETAIL = ("This request_id was already used for a different instruction. Nothing was run. Each "
                               "new instruction needs its own request_id.")
INSTRUCTION_FULL_DETAIL = "Too many instructions are being worked on right now. Nothing was stored; try again shortly."
_INSTRUCTION_DETAILS = {"in_progress": (409, INSTRUCTION_IN_PROGRESS_DETAIL),
                        "failed": (409, INSTRUCTION_FAILED_DETAIL),
                        "conflict": (409, INSTRUCTION_CONFLICT_DETAIL), "full": (503, INSTRUCTION_FULL_DETAIL)}


class InstructionIn(BaseModel):
    """Only the text and the request id: the owner is never named, phoned or typed by the request."""
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=TEXT_MAX)  # kept exactly as typed
    request_id: str = Field(min_length=36, max_length=36)

    _text_ok = field_validator("text")(_not_blank)
    _id_ok = field_validator("request_id")(_uuid)


def owner_instructions_enabled() -> bool:
    """POST /owner/instruction is open: manual outbound mode AND assisted mode (ASSISTED_ENABLED=1, dry run)."""
    return whatsapp.outbound_mode() == "manual" and assisted_enabled()


def _require_owner_instructions() -> None:
    refuse_in_hosted("owner instructions")
    if not owner_instructions_enabled():
        raise HTTPException(404)


@router.post("/owner/instruction", dependencies=[Depends(_require_owner_instructions)])
def owner_instruction(body: InstructionIn):
    """The owner typing to the agent in the dashboard (manual mode, where they have no simulated or Cloud API chat).
    One owner_message run, exactly as the owner's own WhatsApp message would start (whatsapp.run_inbound,
    owner=True): the owner's G1 tool list and every guardrail unchanged. The identity is the server's own: the
    configured OWNER_PHONE's owner party, if the party book has one (as the webhook resolves it); nothing in the
    request names the owner. An instruction approves nothing: anything to a supplier, transporter or buyer still
    becomes an ApprovalRequest the owner decides separately. Stored with channel dashboard, never manual_text.
    Same idempotency rules as /assisted/import, in a separate request_id namespace."""
    from api.deps import get_store
    s = get_store()
    owner_phone = s.settings().owner_phone
    party = s.get_party_by_phone(owner_phone) if owner_phone else None
    party_id = party.id if party is not None and party.type == PartyType.owner else None
    return _run_once(_instructions, body.request_id, _fingerprint("owner", body.text), _INSTRUCTION_DETAILS,
                     "owner instruction",
                     lambda: whatsapp.run_inbound(s, party_id=party_id, owner=True, text=body.text, media_id=None,
                                                  channel=Channel.dashboard))


# ---------------------------------------------------------------- voice-note imports (batch 4)
# POST /assisted/import-audio?party_id=...&request_id=...   body: the audio file's raw bytes (any Content-Type)
#   -> {raw_input_id, run_id, status, replayed, transcript}
# The owner saves a voice note from their own WhatsApp, picks its sender and uploads it. The bytes are transcribed by
# the REAL provider (agent.stt.transcribe_groq; never the fake canned transcripts), then the transcript takes the
# text-import path with channel manual_voice: owner-provided, not webhook-verified, and SPOKEN (never written, so its
# rates are never firm and keep the verbal buffers, even after the owner confirms the read-back).
# The audio is held in memory for this request only: never written to disk, stored or logged. Only its hash is kept.
AUDIO_MAX_BYTES = whatsapp.MAX_MEDIA_BYTES  # 16 MiB, WhatsApp's own audio limit (Groq's is larger)
AUDIO_FORMATS = ("ogg", "m4a", "mp3", "wav", "webm")  # what the content looks like; .opus files are Ogg ("ogg")
STT_FAILED_DETAIL = ("Speech-to-text failed, so nothing was stored and the agent did not run. Check that the "
                     "file is a playable voice note and try again (the same request may be retried).")
NO_SPEECH_DETAIL = ("No speech was transcribed from this audio, so nothing was stored and the agent did not run. "
                    "Try again with a clearer recording, or ask the supplier for a written quotation. Do not "
                    "type a spoken quote in as a text import: that would treat it as a firm written quote.")
LONG_TRANSCRIPT_DETAIL = (f"The transcript is longer than one message allows ({TEXT_MAX} characters), so nothing "
                          "was stored and the agent did not run. Import a shorter voice note.")
AUDIO_FAILED_DETAIL = ("This voice note was transcribed but failed while it was processed. The agent may already "
                       "have stored the message or done part of the work, so it will not be processed again "
                       "automatically. Check Agent activity, the rate book, enquiries and approvals before deciding "
                       "whether another import is needed.")
AUDIO_IN_PROGRESS_DETAIL = ("This voice note is still being transcribed or processed. Wait for it and check Agent "
                            "activity; do not upload it again.")
AUDIO_CONFLICT_DETAIL = ("This request_id was already used for a different sender or audio file. Nothing was "
                         "processed. Each new import needs its own request_id.")
AUDIO_FULL_DETAIL = "Too many voice notes are being processed right now. Nothing was stored; try again shortly."
_AUDIO_DETAILS = {"in_progress": (409, AUDIO_IN_PROGRESS_DETAIL), "failed": (409, AUDIO_FAILED_DETAIL),
                  "conflict": (409, AUDIO_CONFLICT_DETAIL), "full": (503, AUDIO_FULL_DETAIL)}


def audio_import_enabled() -> bool:
    """The one predicate for GET /capabilities' audio_import and for this route: assisted mode (ASSISTED_ENABLED=1,
    dry run) AND real speech-to-text configured (STT_PROVIDER=groq with a non-empty STT_API_KEY). Configured is
    not verified: no provider request is made here, and a wrong key shows up as a failed import (502)."""
    return (assisted_enabled() and os.getenv("STT_PROVIDER") == "groq"
            and bool(os.getenv("STT_API_KEY", "").strip()))


def _require_audio_import() -> None:
    refuse_in_hosted("voice-note import")
    if not audio_import_enabled():
        raise HTTPException(404)


def audio_format(head: bytes) -> str | None:
    """The canonical extension for audio that LOOKS like a supported container, from its first bytes; None
    otherwise. A signature is not proof that the file is valid or decodable: the provider may still refuse it."""
    if head[:4] == b"OggS":
        return "ogg"  # WhatsApp voice notes (Ogg/Opus), whatever the file was called (.opus, .ogg)
    if head[4:8] == b"ftyp":
        return "m4a"  # MP4/M4A (iPhone exports)
    if head[:3] == b"ID3":
        return "mp3"
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0 and (head[1] & 0x06) != 0:
        return "mp3"  # an MPEG audio frame (layer bits non-zero, so never raw AAC/ADTS)
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    return None


async def _read_capped(request: Request, limit: int) -> bytes:
    """The request body, refused with 413 as soon as it passes `limit` bytes, whatever Content-Length says."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and len(declared) < 20 and int(declared) > limit:
        raise HTTPException(413, f"the audio file is larger than {limit // (1024 * 1024)} MiB")
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > limit:
            raise HTTPException(413, f"the audio file is larger than {limit // (1024 * 1024)} MiB")
    return bytes(buf)


def _transcribe(audio: bytes, ext: str) -> str:
    """The real provider, with a server-made file name; never the fake transcripts. Raises on failure."""
    from agent import stt
    return (stt.transcribe_groq(audio, f"voice.{ext}").get("transcript") or "").strip()


def _import_audio(party_id: str, request_id: str, audio: bytes, ext: str) -> dict:
    """Blocking part (run in a worker thread): sender, idempotency, transcription, then one agent run."""
    from api.deps import get_store, require_agent
    s = get_store()
    party = _sender(s, party_id)
    fp = _fingerprint(party.id, hashlib.sha256(audio).hexdigest())  # bound to sender and content, not file name
    known = _lookup(request_id, fp, _audio)
    if known is not None:
        return _answer(*known, _AUDIO_DETAILS)  # a replay: no transcription, no run
    require_agent()  # 503 before anything is claimed
    outcome, response = _claim(request_id, fp, _audio)
    if outcome != "claimed":
        return _answer(outcome, response, _AUDIO_DETAILS)
    try:
        transcript = _transcribe(audio, ext)
    except Exception as e:  # noqa: BLE001 - provider body, key or URL never reach the client or the log
        _release(request_id, _audio)  # nothing stored, no run: the same id may be retried
        log.warning("voice-note import %s: speech-to-text failed (%s)", request_id, type(e).__name__)
        raise HTTPException(502, STT_FAILED_DETAIL) from None
    if not transcript:
        _release(request_id, _audio)
        raise HTTPException(422, NO_SPEECH_DETAIL)
    if len(transcript) > TEXT_MAX:
        _release(request_id, _audio)
        raise HTTPException(422, LONG_TRANSCRIPT_DETAIL)
    try:  # from here the message may be stored and the agent may act: never released, never retried
        out = whatsapp.run_inbound(s, party_id=party.id, owner=False, text=transcript, media_id=None,
                                   channel=Channel.manual_voice)
    except Exception as e:  # noqa: BLE001
        _finish(request_id, "failed", t=_audio)
        log.error("voice-note import %s failed after transcription (%s)", request_id, type(e).__name__)
        raise HTTPException(500, AUDIO_FAILED_DETAIL) from None
    out = dict(out) | {"transcript": transcript}
    _finish(request_id, "done", out, t=_audio)
    return out | {"replayed": False}


@router.post("/assisted/import-audio", dependencies=[Depends(_require_audio_import)])
async def assisted_import_audio(
        request: Request,
        party_id: str = Query(min_length=1, max_length=PARTY_ID_MAX, pattern=r"^[A-Za-z0-9_-]+$"),
        request_id: str = Query(min_length=36, max_length=36)):
    """One saved WhatsApp voice note. The body is the file's bytes (no multipart); its format comes from the content,
    never from the file name or Content-Type. The work runs in a worker thread, so dashboard polling goes on."""
    try:
        request_id = _uuid(request_id)
    except ValueError as e:
        raise HTTPException(422, f"request_id {e}") from None
    audio = await _read_capped(request, AUDIO_MAX_BYTES)
    if not audio:
        raise HTTPException(422, "the audio file is empty")
    ext = audio_format(audio[:16])
    if ext is None:
        raise HTTPException(415, "not a supported audio file: use a voice note saved from WhatsApp (.opus or .ogg), "
                                 "or .m4a, .mp3, .wav or .webm audio")
    return await run_in_threadpool(_import_audio, party_id, request_id, audio, ext)
