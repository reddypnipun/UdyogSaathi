"""Assisted WhatsApp, inbound text (batch 1). OWNER: Tarang.

POST /assisted/import  {party_id, text, request_id}  ->  {raw_input_id, run_id, status, replayed}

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

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from api import whatsapp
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


class ImportIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    party_id: str = Field(min_length=1, max_length=PARTY_ID_MAX, pattern=r"^[A-Za-z0-9_-]+$")
    text: str = Field(min_length=1, max_length=TEXT_MAX)  # kept exactly as pasted
    request_id: str = Field(min_length=36, max_length=36)

    @field_validator("text")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be empty or only whitespace")
        return v  # not stripped: the stored message is exactly what was pasted

    @field_validator("request_id")
    @classmethod
    def _uuid(cls, v: str) -> str:
        if not _UUID_RE.fullmatch(v):
            raise ValueError("must be a UUID like 550e8400-e29b-41d4-a716-446655440000")
        return v.lower()


def assisted_enabled() -> bool:
    return os.getenv("ASSISTED_ENABLED") == "1" and whatsapp.is_dry_run()


def _require_assisted() -> None:
    """404 unless assisted mode is enabled with dry run. A disabled route answers 404 to well-formed JSON, even if
    its fields are invalid; a body that is not valid JSON may still be refused by FastAPI first (422). Either way
    nothing is stored or claimed."""
    if not assisted_enabled():
        raise HTTPException(404)


# ---------------------------------------------------------------- idempotency table
@dataclass
class _Entry:
    fingerprint: str
    state: str  # "in_progress" | "done" | "failed"
    response: dict | None = None


_entries: OrderedDict[str, _Entry] = OrderedDict()
_lock = threading.Lock()


def _fingerprint(party_id: str, text: str) -> str:
    return hashlib.sha256(f"{party_id}\x00{text}".encode("utf-8", "surrogatepass")).hexdigest()


def _seen(request_id: str, fingerprint: str) -> tuple[str, dict | None] | None:
    """What an already-known id means for this request, or None if the id is not known. Caller holds _lock."""
    e = _entries.get(request_id)
    if e is None:
        return None
    if e.fingerprint != fingerprint:
        return "conflict", None
    return e.state, (dict(e.response) if e.response is not None else None)


def _lookup(request_id: str, fingerprint: str):
    with _lock:
        return _seen(request_id, fingerprint)


def _claim(request_id: str, fingerprint: str) -> tuple[str, dict | None]:
    """Atomic check-and-claim: ("claimed", None), the known id's outcome (as _seen), or ("full", None)."""
    with _lock:
        known = _seen(request_id, fingerprint)
        if known is not None:
            return known
        if len(_entries) >= IDEMPOTENCY_CAPACITY:
            oldest_finished = next((k for k, e in _entries.items() if e.state != "in_progress"), None)
            if oldest_finished is None:
                return "full", None
            del _entries[oldest_finished]
        _entries[request_id] = _Entry(fingerprint, "in_progress")
        return "claimed", None


def _finish(request_id: str, state: str, response: dict | None = None) -> None:
    with _lock:
        e = _entries.get(request_id)
        if e is not None and e.state == "in_progress":  # an in-progress entry is never evicted
            e.state, e.response = state, response


def _clear() -> None:
    """Tests only."""
    with _lock:
        _entries.clear()


def _answer(outcome: str, response: dict | None) -> dict:
    if outcome == "done":
        return response | {"replayed": True}
    detail = {"in_progress": (409, IN_PROGRESS_DETAIL), "failed": (409, FAILED_DETAIL),
              "conflict": (409, CONFLICT_DETAIL), "full": (503, FULL_DETAIL)}[outcome]
    raise HTTPException(*detail)


# ---------------------------------------------------------------- route
@router.post("/assisted/import", dependencies=[Depends(_require_assisted)])
def assisted_import(body: ImportIn):
    from api.deps import get_store, require_agent
    s = get_store()
    party = s.get_party(body.party_id)
    if party is None:
        raise HTTPException(404, f"unknown party {body.party_id!r}: pick the sender from the party book")
    if party.type not in SENDER_TYPES:
        raise HTTPException(422, f"party {party.id!r} is a {party.type.value}; only a supplier, transporter or "
                                 "buyer can be the sender of an imported message")
    if whatsapp._is_owner(party.phone, s):
        raise HTTPException(422, f"party {party.id!r} has the owner's number; an imported message can never come "
                                 "from the owner")
    fp = _fingerprint(party.id, body.text)
    known = _lookup(body.request_id, fp)
    if known is not None:
        return _answer(*known)
    require_agent()  # 503 before anything is stored or claimed: the same request_id can be retried later
    outcome, response = _claim(body.request_id, fp)
    if outcome != "claimed":
        return _answer(outcome, response)  # another request claimed it meanwhile (or the table is full)
    try:
        out = whatsapp.run_inbound(s, party_id=party.id, owner=False, text=body.text, media_id=None,
                                   channel=Channel.manual_text)
    except Exception as e:  # noqa: BLE001 - may have stored or done part of the work: never retried
        _finish(body.request_id, "failed")
        log.error("assisted import %s from %s failed after it was claimed (%s)", body.request_id, party.id,
                  type(e).__name__)
        raise HTTPException(500, FAILED_DETAIL) from None
    out = out | {"replayed": False}
    _finish(body.request_id, "done", {k: v for k, v in out.items() if k != "replayed"})
    return out
