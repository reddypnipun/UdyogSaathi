"""WhatsApp Cloud API gateway. OWNER: Tarang.

GET  /webhook/whatsapp  verification handshake (hub.challenge)
POST /webhook/whatsapp  inbound text / audio / button replies (T1.4: signed, deduplicated, processed in background)
send_text(to, body)     outbound (only called by approvals.py and notify_owner delivery)
Docs: developers.facebook.com/docs/whatsapp/cloud-api (check the current Graph API version on Day 1).

Inbound webhook (T1.4):
- X-Hub-Signature-256 = "sha256=" + HMAC-SHA256(WHATSAPP_APP_SECRET, raw body), compared in constant time.
  Wrong or missing -> 403. An empty secret skips the check with a warning (local development only).
- Status updates (value.statuses) are ignored. Every message in every entry/change is handled; a message is
  validated before its id is claimed, and unsupported or malformed messages are ignored.
- The route answers 200 at once; each new message runs in its own FastAPI background task, and a failure in one
  is logged and never stops the others.
- Logs show phone numbers masked (last 4 digits) and never message text, captions or other payload content.

Duplicate filter: known limits (accepted for the local single-worker demo):
- Process-local memory: lost on restart (including `uvicorn --reload`), so a retry after a restart runs again.
- Not shared between workers: run ONE worker until message ids live in the database.
- The id is claimed when the message arrives, before processing. Meta does not retry after our 200, so a message
  whose background processing fails is logged, not redelivered.
- Bounded to MAX_SEEN_IDS ids; the oldest are forgotten first.
- Background runs from different requests may overlap on the in-memory store (fine at demo volume).

/simulate/message calls handle_inbound directly: synchronous, no signature and no duplicate filter (no message id).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import threading
from collections import OrderedDict
from datetime import datetime

import httpx
from fastapi import APIRouter, BackgroundTasks, Request, Response
from fastapi.responses import JSONResponse

from shared.models import AgentEvent, Channel, EventKind, RawInput

log = logging.getLogger(__name__)
router = APIRouter()
GRAPH = os.getenv("WHATSAPP_GRAPH_URL", "https://graph.facebook.com/v21.0")  # confirm version on Day 1

MAX_SEEN_IDS = 10_000
_seen_ids: OrderedDict[str, None] = OrderedDict()
_seen_lock = threading.Lock()
_MAX_PHONE_DIGITS = 20


def mask_phone(phone) -> str:
    """For logs: all but the last 4 digits hidden; 4 digits or fewer are hidden completely."""
    p = str(phone or "")
    return "******" + p[-4:] if len(p) > 4 else "****"


def _is_owner(phone: str | None, store) -> bool:
    """Owner only when OWNER_PHONE is configured and matches. An empty OWNER_PHONE means nobody is the owner."""
    owner = store.settings().owner_phone
    return bool(owner) and bool(phone) and phone == owner


# ---------------------------------------------------------------- verification handshake
@router.get("/webhook/whatsapp")
def verify(request: Request):
    q = request.query_params
    expected = os.getenv("WHATSAPP_VERIFY_TOKEN", "")
    token = q.get("hub.verify_token", "")
    if (q.get("hub.mode") == "subscribe" and expected
            and hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))):
        return Response(q.get("hub.challenge", ""), media_type="text/plain")
    return Response(status_code=403)


# ---------------------------------------------------------------- inbound webhook
def _signature_ok(raw: bytes, header: str | None) -> bool:
    """Constant-time check of X-Hub-Signature-256. Never raises: any odd header is just 'not valid'."""
    secret = os.getenv("WHATSAPP_APP_SECRET", "")
    if not secret:
        log.warning("webhook signature check skipped: WHATSAPP_APP_SECRET is empty (local development only)")
        return True
    if not header:
        return False
    try:
        given = header.encode("utf-8")
    except UnicodeError:
        return False
    expected = ("sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()).encode("ascii")
    return hmac.compare_digest(given, expected)


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _nonempty_str(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _parse_message(m) -> tuple[str, str, tuple] | None:
    """(message id, handler name, handler args) for a supported, well-formed message; None otherwise."""
    m = _dict(m)
    mid, phone = _nonempty_str(m.get("id")), _nonempty_str(m.get("from"))
    if not mid or not phone or not phone.isdigit() or len(phone) > _MAX_PHONE_DIGITS:
        return None
    kind = m.get("type")
    if kind == "text":
        body = _nonempty_str(_dict(m.get("text")).get("body"))
        return (mid, "inbound", (phone, body, None, "text")) if body else None
    if kind == "audio":
        media_id = _nonempty_str(_dict(m.get("audio")).get("id"))
        return (mid, "inbound", (phone, None, media_id, "voice")) if media_id else None
    if kind == "interactive":
        inter = _dict(m.get("interactive"))
        if inter.get("type") == "button_reply":  # e.g. "confirm_rate:rate_12"
            button_id = _nonempty_str(_dict(inter.get("button_reply")).get("id"))
            return (mid, "button", (phone, button_id)) if button_id else None
    return None


def _iter_messages(body):
    """Every message in every entry/change. value.statuses (delivery receipts) are never read."""
    for entry in _list(_dict(body).get("entry")):
        for change in _list(_dict(entry).get("changes")):
            yield from _list(_dict(_dict(change).get("value")).get("messages"))


def _claim_message_id(message_id: str) -> bool:
    """True the first time an id is seen (check and add in one step), False for a duplicate."""
    with _seen_lock:
        if message_id in _seen_ids:
            return False
        _seen_ids[message_id] = None
        while len(_seen_ids) > MAX_SEEN_IDS:
            _seen_ids.popitem(last=False)
        return True


def _run_safely(handler: str, args: tuple) -> None:
    """Background task for one message. Failures are logged without phone numbers or content."""
    try:
        if handler == "button":
            handle_button(*args)
        else:
            handle_inbound(*args)
    except Exception as e:  # noqa: BLE001 - one bad message must not stop the others or crash the worker
        log.error("webhook %s message from %s failed: %s", handler, mask_phone(args[0]), type(e).__name__)


@router.post("/webhook/whatsapp")
async def inbound(request: Request, background: BackgroundTasks):
    """Verify, dedupe, answer 200 fast (Meta retries slow webhooks); the agent runs in background tasks."""
    raw = await request.body()
    if not _signature_ok(raw, request.headers.get("x-hub-signature-256")):
        log.warning("webhook rejected: missing or invalid signature")
        return Response(status_code=403)
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):  # bad JSON, bad UTF-8, absurd nesting
        log.warning("webhook rejected: body is not valid JSON")
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    ignored = 0
    for m in _iter_messages(body):
        parsed = _parse_message(m)
        if parsed is None:
            ignored += 1
            continue
        mid, handler, args = parsed
        if not _claim_message_id(mid):
            log.info("webhook duplicate %s message from %s ignored", handler, mask_phone(args[0]))
            continue
        background.add_task(_run_safely, handler, args)
    if ignored:
        log.info("webhook ignored %d unsupported or malformed message(s)", ignored)
    return {"ok": True}


def handle_inbound(from_phone: str, text: str | None, media_id: str | None, channel: str):
    from api.deps import get_store, process_event
    s = get_store()
    party = s.get_party_by_phone(from_phone)
    is_owner = _is_owner(from_phone, s)
    raw = RawInput(id=s.new_id("raw"), party_id=party.id if party else None,
                   channel=Channel.voice if media_id else Channel(channel if channel != "voice" else "voice"),
                   text=text, media_id=media_id, received_at=datetime.now())
    s.raw[raw.id] = raw  # TODO(Tarang): store.add_raw_input in SqlStore
    if media_id and not text:
        from agent.evals.fixtures import FAKE_TRANSCRIPTS  # STT_PROVIDER=fake path for the demo
        if os.getenv("STT_PROVIDER", "fake") == "fake":
            raw.text = FAKE_TRANSCRIPTS.get(media_id)
    kind = EventKind.owner_message if is_owner else EventKind.inbound_message
    run = process_event(AgentEvent(id=s.new_id("ev"), kind=kind, party_id=None if is_owner else raw.party_id,
                                   raw_input_id=raw.id, text=raw.text, created_at=raw.received_at))
    return {"raw_input_id": raw.id, "run_id": run.id, "status": run.status}


def handle_button(from_phone: str, button_id: str):
    """Deterministic, no LLM: confirm_rate:<id>, approve:<approval_id>, reject:<approval_id>."""
    from api.approvals import decide
    from api.deps import get_store
    s = get_store()
    if not _is_owner(from_phone, s):
        log.warning("button reply from non-owner %s ignored", mask_phone(from_phone))
        return  # only the owner can confirm or approve
    action, _, ident = button_id.partition(":")
    if action == "confirm_rate":
        for r in s.rates + s.freight:
            if r.id == ident:
                r.confirmed_by_owner = True
    elif action in ("approve", "reject"):
        decide(ident, approved=action == "approve", by="owner_whatsapp")


def send_text(to_phone: str, body: str) -> dict:
    """Plain text (inside the 24-hour window). TODO(Tarang, T2.2): buttons via type=interactive."""
    if os.getenv("WHATSAPP_DRY_RUN", "1") == "1":
        print(f"[DRY RUN] WhatsApp text to {mask_phone(to_phone)} not sent")  # never the body: it may be a quote
        return {"dry_run": True}
    r = httpx.post(f"{GRAPH}/{os.environ['WHATSAPP_PHONE_NUMBER_ID']}/messages",
                   headers={"Authorization": f"Bearer {os.environ['WHATSAPP_TOKEN']}"},
                   json={"messaging_product": "whatsapp", "to": to_phone, "type": "text", "text": {"body": body}},
                   timeout=15)
    r.raise_for_status()
    return r.json()
