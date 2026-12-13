"""WhatsApp Cloud API gateway. OWNER: Tarang.

GET  /webhook/whatsapp  verification handshake (hub.challenge)
POST /webhook/whatsapp  inbound text / audio / button replies (T1.4: signed, deduplicated, processed in background)
send_text(to, body)     outbound text: approvals.py (to parties, after approval) and owner notifications
send_buttons(to, body, buttons)  outbound reply buttons, owner notifications only
deliver_run_notifications(...)   after each agent run (api.deps.process_event): owner messages, rate read-backs,
                                 new pending approvals -> OWNER_PHONE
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

Voice-note media (T2.1): download_media(media_id) -> (bytes, mime_type), called by agent/tools/read_tools.py.
- WhatsApp media id: GET {WHATSAPP_GRAPH_URL}/{media_id} for the metadata, then GET its url, both with the bearer
  token. The token is only sent to https://graph.facebook.com (a /vNN.N path) and https://lookaside.fbsbx.com, port
  443, no credentials in the URL, no redirects followed. Meta's docs name graph.facebook.com; lookaside.fbsbx.com is
  the media host Meta returns in practice (the docs show only a placeholder), so another host fails closed.
- 15 s timeouts. Each request is retried once on a timeout, connection error, 429 or 5xx. A 404 on the download
  means the URL expired (Meta's guidance): fetch a fresh URL once. At most 8 requests in all.
- Audio only (Meta's list: aac, amr, mpeg, mp4, ogg), 1 byte to MAX_MEDIA_BYTES, counted while reading the raw
  body (Accept-Encoding: identity; a compressed body is refused). The metadata file_size and sha256 are checked
  when Meta sends them. The metadata is streamed the same way, up to MAX_METADATA_BYTES. Error and redirect bodies
  are never read.
- "local:<name>" reads samples/voice/<name> instead (development only, LOCAL_MEDIA_ENABLED=1, never through the
  webhook, never falls back to Meta). Not an access control: keep the server local.
- Errors are MediaError with a short reason: never the token, the signed URL, a response body or audio, and never
  chained to the httpx error. Log redaction covers this module's logs and the httpx/httpcore loggers: a signed
  media URL shows as its host. It cannot cover a custom handler or tracing tool that reads requests directly.
"""
from __future__ import annotations

import hashlib
import hmac
import itertools
import json
import logging
import os
import re
import threading
from collections import OrderedDict, deque
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, BackgroundTasks, Request, Response
from fastapi.responses import JSONResponse

from api.workspace_context import refuse_in_hosted
from shared.models import AgentEvent, ApprovalStatus, Basis, Channel, EventKind, FreightRate, RawInput

log = logging.getLogger(__name__)
# Hosted mode (Batch 5.3b): the webhook, sends, media, button/rate handling and owner notifications use one business
# number, one process-wide dedupe set, one simulated outbox and OWNER_PHONE matching, so each entry point below calls
# refuse_in_hosted() first. Local behaviour is unchanged (the guard is a no-op there).
router = APIRouter()
GRAPH = os.getenv("WHATSAPP_GRAPH_URL", "https://graph.facebook.com/v21.0")  # confirm version on Day 1

MAX_SEEN_IDS = 10_000
MAX_WEBHOOK_JSON_DEPTH = 64  # Meta payloads are under 10 levels; enforced here, not left to the Python version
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
    refuse_in_hosted("the WhatsApp webhook")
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


def _parse_webhook_json(raw: bytes):
    """(body, "ok") | (None, "too_deep") | (None, "invalid"). The body is decoded exactly as json.loads(bytes)
    would (UTF-8, UTF-8 with BOM, UTF-16/32 LE/BE), so the depth check sees the same characters the parser will and
    no accepted encoding can hide nesting from it. Depth is checked BEFORE parsing."""
    try:
        text = raw.decode(json.detect_encoding(raw), "surrogatepass")
    except ValueError:  # bad UTF-8 / UTF-16 / UTF-32
        return None, "invalid"
    depth = _json_depth(text)
    if depth > MAX_WEBHOOK_JSON_DEPTH:
        return None, "too_deep"
    if depth < 0:  # a closer before its opener: never valid JSON
        return None, "invalid"
    try:
        return json.loads(text), "ok"
    except (ValueError, RecursionError):  # bad JSON; RecursionError kept only as a second line of defence
        return None, "invalid"


def _json_depth(text: str) -> int:
    """Deepest array/object nesting in JSON text, or -1 if a closer comes before its opener. One pass, no recursion,
    constant extra space. Stops counting as soon as MAX_WEBHOOK_JSON_DEPTH is passed. Brackets inside strings do not
    count; inside a string a backslash escapes the next character (so \\" stays in the string, \\\\ does not)."""
    depth = deepest = 0
    in_string = escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "[" or ch == "{":
            depth += 1
            if depth > deepest:
                deepest = depth
                if deepest > MAX_WEBHOOK_JSON_DEPTH:
                    return deepest
        elif ch == "]" or ch == "}":
            depth -= 1
            if depth < 0:
                return -1
    return deepest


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
    if kind == "audio":  # a Meta media id only: never "local:..." (development audio) or anything path-like
        media_id = _nonempty_str(_dict(m.get("audio")).get("id"))
        return (mid, "inbound", (phone, None, media_id, "voice")) if media_id and _MEDIA_ID_RE.fullmatch(media_id) else None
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
    refuse_in_hosted("the WhatsApp webhook")  # before the body is read, a message id is claimed or a task scheduled
    raw = await request.body()
    if not _signature_ok(raw, request.headers.get("x-hub-signature-256")):
        log.warning("webhook rejected: missing or invalid signature")
        return Response(status_code=403)
    body, valid = _parse_webhook_json(raw)
    if valid == "too_deep":
        log.warning("webhook rejected: JSON nested deeper than %d", MAX_WEBHOOK_JSON_DEPTH)
        return JSONResponse({"ok": False, "error": "JSON nested too deeply"}, status_code=400)
    if valid != "ok":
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
    refuse_in_hosted("inbound WhatsApp messages")
    from api.deps import get_store
    s = get_store()
    party = s.get_party_by_phone(from_phone)
    is_owner = _is_owner(from_phone, s)
    if media_id and not text and os.getenv("STT_PROVIDER", "fake") == "fake":
        from agent.evals.fixtures import FAKE_TRANSCRIPTS  # STT_PROVIDER=fake path for the demo
        text = FAKE_TRANSCRIPTS.get(media_id)
    return run_inbound(s, party_id=party.id if party else None, owner=is_owner, text=text, media_id=media_id,
                       channel=Channel.voice if media_id else Channel(channel if channel != "voice" else "voice"))


def run_inbound(s, *, party_id: str | None, owner: bool, text: str | None, media_id: str | None,
                channel: Channel) -> dict:
    """The one inbound core, after the sender is resolved (by phone: handle_inbound; by party id: api.assisted).
    Stores the RawInput unchanged (with its transcript, if any) before the agent runs, then one agent run:
    owner_message for the owner, otherwise inbound_message from party_id (untrusted; G1 by that party's role)."""
    from api.deps import process_event
    raw = RawInput(id=s.new_id("raw"), party_id=party_id, channel=channel, text=text, media_id=media_id,
                   received_at=datetime.now())
    s.save_raw_input(raw)
    kind = EventKind.owner_message if owner else EventKind.inbound_message
    run = process_event(AgentEvent(id=s.new_id("ev"), kind=kind, party_id=None if owner else raw.party_id,
                                   raw_input_id=raw.id, text=raw.text, created_at=raw.received_at))
    return {"raw_input_id": raw.id, "run_id": run.id, "status": run.status}


def decide_rate(rate_id: str, confirm: bool) -> str:
    """The owner's decision on a staged rate (dashboard route or WhatsApp button; callers check it is the owner).
    One atomic store step (AgentStore.decide_rate). Only a NEW rejection, once stored, starts one agent run that asks
    the owner what was wrong; repeats, conflicts and unknown ids change nothing and start nothing."""
    refuse_in_hosted("rate decisions")
    from api.deps import get_store, process_event
    s = get_store()
    outcome = s.decide_rate(rate_id, confirm)
    if outcome != "rejected":
        if outcome in ("conflict", "not_found"):
            log.info("rate decision refused: %s", outcome)
        return outcome
    r = s.get_rate(rate_id)
    party = s.get_party(r.party_id) if r else None
    what = (f"freight {r.route_from} to {r.route_to}" if isinstance(r, FreightRate) else r.material) if r else "rate"
    # no prices or quantities here: the agent must not re-read figures from this text
    text = (f"[button] The owner tapped Wrong on the read-back of rate {rate_id} "
            f"({party.name if party else 'unknown party'}, {what}). It is rejected and will never be used. "
            "Ask the owner what was wrong; do not stage it again.")
    try:  # best effort: the rejection is already stored and stands; no retry
        process_event(AgentEvent(id=s.new_id("ev"), kind=EventKind.owner_message, party_id=None, text=text,
                                 created_at=datetime.now()))
    except Exception as e:  # noqa: BLE001 - type only: the message may hold phone numbers or event text
        log.error("rate %s rejected; the follow-up agent run failed (%s)", rate_id, type(e).__name__)
    return outcome


BUTTON_ACTIONS = ("confirm_rate", "reject_rate", "approve", "reject")
_RATE_CODES = {"confirmed": 200, "rejected": 200, "already_confirmed": 200, "already_rejected": 200,
               "conflict": 409, "not_found": 404}


def handle_button(from_phone: str, button_id: str) -> dict:
    """Deterministic, no LLM: confirm_rate:<id>, reject_rate:<id>, approve:<approval_id>, reject:<approval_id>.
    The one handler for WhatsApp button replies and POST /simulate/button. Returns what happened:
    {"ok", "status_code", "button", ...}: a rate decision adds "outcome"; an approval adds decide()'s result, or
    its 502 "detail" (the owner is then told once by text). A 409 / 422 from decide() is raised unchanged."""
    refuse_in_hosted("WhatsApp buttons")  # owner identity here is a phone match: hosted owners come from 5.4 auth
    from api.approvals import decide
    from api.deps import get_store
    s = get_store()
    if not _is_owner(from_phone, s):
        log.warning("button reply from non-owner %s ignored", mask_phone(from_phone))
        return {"ok": False, "status_code": 403, "button": button_id, "detail": "only the owner can use buttons"}
    action, _, ident = button_id.partition(":") if isinstance(button_id, str) else ("", "", "")
    if action not in BUTTON_ACTIONS or not ident or not _BUTTON_ID_RE.fullmatch(button_id):
        log.info("unsupported button id ignored")
        return {"ok": False, "status_code": 422, "button": button_id, "detail": "unsupported button id"}
    if action in ("confirm_rate", "reject_rate"):
        outcome = decide_rate(ident, confirm=action == "confirm_rate")
        code = _RATE_CODES.get(outcome, 409)
        return {"ok": code == 200, "status_code": code, "button": button_id, "outcome": outcome}
    from fastapi import HTTPException
    try:
        result = decide(ident, approved=action == "approve", by="owner_whatsapp")
    except HTTPException as e:
        if e.status_code != 502:
            raise  # 409 / 422: unchanged (logged by the webhook task)
        # The approval stands and nothing is resent; on WhatsApp nobody sees the 502, so tell the owner once.
        # One attempt only: if this fails too, it is logged and nothing else is sent (no retry, no loop).
        try:
            send_text(from_phone, str(e.detail))  # the owner, already checked above; detail has no body/phone
        except Exception as err:  # noqa: BLE001
            log.warning("approval %s send failure: the owner could not be told (%s)", ident,
                        type(err).__name__)
        return {"ok": False, "status_code": 502, "button": button_id, "detail": str(e.detail)}
    return {"status_code": 200, "button": button_id, **result}


# ---------------------------------------------------------------- voice-note media (T2.1)
MEDIA_TIMEOUT = 15.0
MAX_MEDIA_BYTES = 16 * 1024 * 1024  # WhatsApp's audio limit
MAX_METADATA_BYTES = 64 * 1024
GRAPH_HOSTS = frozenset({"graph.facebook.com"})
MEDIA_HOSTS = frozenset({"lookaside.fbsbx.com"})
AUDIO_MIME = frozenset({"audio/aac", "audio/amr", "audio/mpeg", "audio/mp4", "audio/ogg"})
LOCAL_PREFIX = "local:"
LOCAL_MEDIA_DIR = Path(__file__).resolve().parent.parent / "samples" / "voice"  # fixed; real recordings git-ignored
LOCAL_MIME = {"ogg": "audio/ogg", "opus": "audio/opus", "mp3": "audio/mpeg", "m4a": "audio/mp4", "wav": "audio/wav"}
_MEDIA_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_LOCAL_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\.(ogg|opus|mp3|m4a|wav)")
_GRAPH_PATH_RE = re.compile(r"(/v\d{1,3}\.\d{1,3})?/?")
_SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")
_DIGITS_RE = re.compile(r"[0-9]{1,15}")  # ASCII digits only (str.isdigit also accepts "²"), never a huge number
_SIGNED_URL_RE = re.compile(r"https?://[^\s\"'<>]*fbsbx\.com[^\s\"'<>]*", re.IGNORECASE)


class MediaError(RuntimeError):
    """A voice note could not be fetched. The message is safe to log: no token, URL, body or audio."""


class _RedactMediaUrls(logging.Filter):
    """Media URLs are signed: keep only the host. httpx logs each request URL at INFO (as an argument); httpcore's
    DEBUG trace logs response headers, e.g. a redirect's Location (in the message text). Request headers, so the
    token, are logged by neither (checked against the installed httpx and httpcore; a future version may differ)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _redact(record.msg)
        if isinstance(record.args, tuple) and record.args:
            record.args = tuple(_redact(a) for a in record.args)
        return True


def _redact(arg):
    if isinstance(arg, httpx.URL):
        return f"{arg.scheme}://{arg.host}/<redacted>" if arg.host in MEDIA_HOSTS else arg
    if isinstance(arg, str):
        return _SIGNED_URL_RE.sub("https://lookaside.fbsbx.com/<redacted>", arg)
    return arg


# A logger's filter only sees records logged on that exact logger, so each one httpx/httpcore uses is listed.
for _name in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2", "httpcore.proxy", "httpcore.socks"):
    _logger = logging.getLogger(_name)
    if not any(isinstance(f, _RedactMediaUrls) for f in _logger.filters):
        _logger.addFilter(_RedactMediaUrls())


def _trusted_url(url, hosts: frozenset[str]):
    """The split URL if it is https on port 443 to one of `hosts` with no credentials; None otherwise."""
    if not isinstance(url, str) or not url or len(url) > 4096 or "\\" in url:
        return None
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:  # bad port or brackets
        return None
    if parts.scheme != "https" or "@" in parts.netloc or parts.username is not None or parts.password is not None:
        return None
    if (parts.hostname or "") not in hosts or port not in (None, 443):
        return None
    return parts


def _graph_base() -> str:
    base = os.getenv("WHATSAPP_GRAPH_URL", "https://graph.facebook.com/v21.0")
    parts = _trusted_url(base, GRAPH_HOSTS)
    if parts is None or "?" in base or "#" in base or not _GRAPH_PATH_RE.fullmatch(parts.path):
        raise MediaError("WHATSAPP_GRAPH_URL is not a trusted Graph API address")
    return base.rstrip("/")


def _mime_base(mime: str) -> str:
    return mime.split(";")[0].strip().lower()


def _transient(status: int) -> bool:
    return status == 429 or status >= 500


def _http_failure(stage: str, status: int) -> str:
    if 300 <= status < 400:
        return f"{stage} refused a redirect (HTTP {status})"
    return f"{stage} failed: HTTP {status}"


def _headers(token: str) -> dict:
    # identity: no gzip/br, so the size limit counts the bytes that actually arrive (no decompression bomb)
    return {"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}


def download_media(media_id: str, *, client: httpx.Client | None = None) -> tuple[bytes, str]:
    """Voice-note audio and its mime type (e.g. "audio/ogg; codecs=opus"). Raises MediaError (see module docstring).
    `client` is for tests (httpx.MockTransport); redirects are refused and timeouts set on every request anyway."""
    refuse_in_hosted("WhatsApp media download")
    if isinstance(media_id, str) and media_id.startswith(LOCAL_PREFIX):
        return _load_local(media_id[len(LOCAL_PREFIX):])  # never falls back to Meta
    if not isinstance(media_id, str) or not _MEDIA_ID_RE.fullmatch(media_id):
        raise MediaError("not a WhatsApp media id")
    token = os.getenv("WHATSAPP_TOKEN", "")
    if not token:
        raise MediaError("WHATSAPP_TOKEN is not set")
    meta_url = f"{_graph_base()}/{media_id}"
    own = client is None
    client = client or httpx.Client(timeout=MEDIA_TIMEOUT, follow_redirects=False)
    try:
        for _ in range(2):  # a 404 on the download = expired URL: fetch a fresh one, once
            url, mime, size, digest = _metadata(client, meta_url, token, media_id)
            data = _download(client, url, token, _mime_base(mime))
            if data is not None:
                break
        else:
            raise MediaError("media download failed: HTTP 404 twice")
    finally:
        if own:
            client.close()
    if size is not None and len(data) != size:
        raise MediaError("voice note size does not match the metadata")
    if digest is not None and not hmac.compare_digest(hashlib.sha256(data).hexdigest(), digest.lower()):
        raise MediaError("voice note sha256 does not match the metadata")
    log.info("downloaded WhatsApp voice note (%d bytes, %s)", len(data), _mime_base(mime))
    return data, mime


def _fetch(client: httpx.Client, url: str, token: str, stage: str, read) -> bytes | int:
    """Streamed GET: read(response) for a 200, else the status code (the body of an error or redirect is never
    read). One retry on a timeout, connection error, 429 or 5xx. Exceptions never carry the URL."""
    failure = f"{stage} failed"
    for attempt in range(2):
        try:
            with client.stream("GET", url, headers=_headers(token), timeout=MEDIA_TIMEOUT, follow_redirects=False) as r:
                if r.status_code == 200:
                    return read(r)
                status = r.status_code
        except httpx.TimeoutException:
            failure = f"{stage} timed out"
            continue
        except httpx.HTTPError:
            failure = f"{stage} could not connect"
            continue
        except (httpx.InvalidURL, ValueError):  # message may hold the (signed) URL: replaced, never chained
            failure = f"{stage} has an invalid URL"
            break
        if _transient(status) and attempt == 0:
            continue
        return status
    raise MediaError(failure)


def _read_body(r: httpx.Response, stage: str, limit: int, into: bytearray | None = None) -> bytes:
    """Body read in chunks, stopped as soon as it passes `limit` (Content-Length is checked but not trusted alone).
    Any Content-Encoding but identity is refused before reading, so httpx never decompresses: the limit counts the
    bytes that arrived, and no small compressed body can expand in memory."""
    encoding = r.headers.get("content-encoding")
    if encoding and encoding.strip().lower() != "identity":
        raise MediaError(f"{stage} is compressed (unexpected Content-Encoding)")
    declared = r.headers.get("content-length")
    if declared is not None and not _DIGITS_RE.fullmatch(declared):
        raise MediaError(f"{stage} has a bad Content-Length")
    if declared is not None and int(declared) > limit:
        raise MediaError(f"{stage} is over the size limit")
    buf = into if into is not None else bytearray()  # `into` keeps what arrived even if reading then fails
    for chunk in r.iter_bytes():  # identity only (checked above): no decoding happens
        buf += chunk
        if len(buf) > limit:
            raise MediaError(f"{stage} is over the size limit")
    return bytes(buf)


def _metadata(client: httpx.Client, meta_url: str, token: str, media_id: str):
    """(url, mime, file_size or None, sha256 or None) from Meta, every field checked before it is used."""
    raw = _fetch(client, meta_url, token, "media metadata",
                 lambda r: _read_body(r, "media metadata", MAX_METADATA_BYTES))
    if isinstance(raw, int):
        raise MediaError(_http_failure("media metadata", raw))
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):  # bad JSON or UTF-8, huge integers, absurd nesting
        body = None
    if not isinstance(body, dict):
        raise MediaError("media metadata is not a JSON object")
    url = body.get("url")
    if _trusted_url(url, MEDIA_HOSTS) is None:
        raise MediaError("media URL is not a trusted Meta address")
    mime = body.get("mime_type")
    if (not isinstance(mime, str) or len(mime) > 100 or any(ord(c) < 32 or ord(c) == 127 for c in mime)
            or _mime_base(mime) not in AUDIO_MIME):
        raise MediaError("media is not a supported audio type")
    size = body.get("file_size")
    if isinstance(size, str) and _DIGITS_RE.fullmatch(size):
        size = int(size)
    if size is not None and (isinstance(size, bool) or not isinstance(size, int) or size < 0):
        raise MediaError("media metadata has a bad file_size")
    if size == 0:
        raise MediaError("voice note is empty")
    if size is not None and size > MAX_MEDIA_BYTES:
        raise MediaError("voice note is over the size limit")
    digest = body.get("sha256")
    if digest is not None and not (isinstance(digest, str) and _SHA256_RE.fullmatch(digest)):
        raise MediaError("media metadata has a bad sha256")
    if body.get("id") is not None and body.get("id") != media_id:
        raise MediaError("media metadata is for another media id")
    return url, mime, size, digest


def _download(client: httpx.Client, url: str, token: str, mime_base: str) -> bytes | None:
    """The audio, or None on a 404 (expired URL)."""
    result = _fetch(client, url, token, "media download", lambda r: _read_audio(r, mime_base))
    if result == 404:
        return None
    if isinstance(result, int):
        raise MediaError(_http_failure("media download", result))
    return result


def _read_audio(r: httpx.Response, mime_base: str) -> bytes:
    ctype = r.headers.get("content-type")
    if ctype and _mime_base(ctype) not in (mime_base, "application/octet-stream"):
        raise MediaError("media download has an unexpected content type")
    data = _read_body(r, "media download", MAX_MEDIA_BYTES)
    if not data:
        raise MediaError("voice note is empty")
    return data


def _load_local(name: str) -> tuple[bytes, str]:
    """samples/voice/<name> for development (LOCAL_MEDIA_ENABLED=1). A plain file name only; symlinks refused."""
    if os.getenv("LOCAL_MEDIA_ENABLED", "0") != "1":
        raise MediaError("local media is disabled (development only: LOCAL_MEDIA_ENABLED=1)")
    m = _LOCAL_NAME_RE.fullmatch(name)
    if not m:
        raise MediaError("local media name is not allowed")
    folder = LOCAL_MEDIA_DIR.resolve()
    path = folder / name
    data = None
    try:
        if not path.is_symlink() and path.resolve(strict=True).parent == folder and path.is_file():
            with path.open("rb") as f:
                data = f.read(MAX_MEDIA_BYTES + 1)
    except OSError:
        data = None
    if data is None:
        raise MediaError("local media file not found or not readable")
    if len(data) > MAX_MEDIA_BYTES:
        raise MediaError("local voice note is over the size limit")
    if not data:
        raise MediaError("local voice note is empty")
    log.info("loaded local development voice note (%d bytes)", len(data))
    return data, LOCAL_MIME[m.group(1)]


# ---------------------------------------------------------------- outbound messages (T2.2)
# Dry run unless WHATSAPP_DRY_RUN is exactly "0". Live: one POST to the trusted Graph host, never retried (a retry
# can deliver twice), redirects refused. Outcome per message:
#   dry_run  simulated, nothing left this process      sent     Meta accepted it (message id); NOT proof of delivery
#   failed   known not accepted (bad input/config, 4xx, connection refused, redirect)
#   unknown  timeout, 5xx or an unreadable 2xx: it may or may not have been delivered
#   skipped  nobody to send to (OWNER_PHONE not set)
# Every attempt goes in a bounded process-local transport log; only dry_run entries keep the body.
TRANSPORT_LOG_MAX = 200
TEXT_MAX = 4096  # WhatsApp text body limit
BUTTON_BODY_MAX = 1024  # interactive body limit
MAX_SEND_RESPONSE_BYTES = 64 * 1024
_RECIPIENT_RE = re.compile(r"[0-9]{8,15}")  # E.164 digits, no "+"
_PHONE_NUMBER_ID_RE = re.compile(r"[0-9]{1,32}")
_BUTTON_ID_RE = re.compile(r"(confirm_rate|reject_rate|approve|reject):[A-Za-z0-9_-]{1,128}")
_WAMID_RE = re.compile(r"[A-Za-z0-9._=:+/-]{1,256}")
_transport_log: deque[dict] = deque(maxlen=TRANSPORT_LOG_MAX)
_transport_lock = threading.Lock()
_transport_seq = itertools.count(1)


class OutboundError(RuntimeError):
    """A message was not confirmed as accepted by Meta. `status` is "failed" (known not accepted) or "unknown" (it
    may or may not have been delivered). Safe to log: no body, token or phone."""

    def __init__(self, message: str, status: str = "failed"):
        super().__init__(message)
        self.status = status


def is_dry_run() -> bool:
    """The one dry-run rule: nothing is sent unless WHATSAPP_DRY_RUN is exactly "0"."""
    return os.getenv("WHATSAPP_DRY_RUN", "1") != "0"


OUTBOUND_MODES = ("cloud", "manual")


def outbound_mode() -> str:
    """WHATSAPP_OUTBOUND_MODE: "cloud" (unset or empty: the default; dry run or the WhatsApp Cloud API as before) or
    "manual" (Assisted WhatsApp: the app never sends; the owner sends approved messages through Click-to-Chat).
    Anything else is "invalid" and fails closed: nothing is sent and approvals cannot be approved."""
    v = os.getenv("WHATSAPP_OUTBOUND_MODE", "")
    if v == "":
        return "cloud"
    return v if v in OUTBOUND_MODES else "invalid"


def transport_log() -> list[dict]:
    """Copies of the logged send attempts, oldest first (values are immutable: str, tuple, int, None)."""
    with _transport_lock:
        return [dict(e) for e in _transport_log]


def simulated_outbox() -> list[dict]:
    """The dry-run sends in the transport log, oldest first, as new objects (for GET /simulate/outbox). Live
    attempts and messages refused before sending are left out; recipients are masked as in the log."""
    with _transport_lock:
        entries = [e for e in _transport_log if e["status"] == "dry_run"]
    return [{"seq": e["seq"], "at": e["at"], "to": e["to"], "kind": e["kind"], "body": e["body"],
             "buttons": [{"id": i, "title": t} for i, t in e.get("buttons") or ()]} for e in entries]


def _clear_transport_log() -> None:
    with _transport_lock:
        _transport_log.clear()


def _record(to, kind: str, button_ids: tuple, status: str, *, body: str | None = None,
            message_id: str | None = None, reason: str | None = None, buttons: tuple = ()) -> dict:
    dry = status == "dry_run"  # only simulated sends keep their content (body, button titles)
    entry = {"at": datetime.now().isoformat(timespec="seconds"), "to": mask_phone(to), "kind": kind,
             "button_ids": button_ids, "status": status, "message_id": message_id, "reason": reason,
             "body": body if dry else None, "buttons": tuple(buttons) if dry else None}
    with _transport_lock:
        entry["seq"] = next(_transport_seq)
        _transport_log.append(entry)
    log.info("whatsapp %s to %s: %s", kind, entry["to"], status)  # never the body
    return dict(entry)


def _button_ids(buttons) -> tuple:
    try:
        return tuple(b[0] for b in buttons if isinstance(b[0], str) and _BUTTON_ID_RE.fullmatch(b[0]))
    except (TypeError, IndexError, KeyError):
        return ()


def _check_message(to, kind: str, body, buttons) -> str | None:
    """Why this message must not be sent, or None. Checked before dry run and before any network use."""
    if not isinstance(to, str) or not _RECIPIENT_RE.fullmatch(to):
        return "recipient is not a phone number in international digits"
    if not isinstance(body, str) or not body or len(body) > (TEXT_MAX if kind == "text" else BUTTON_BODY_MAX):
        return "message body is empty, not text or too long"
    if kind == "buttons":
        if not isinstance(buttons, (list, tuple)) or not 1 <= len(buttons) <= 3:
            return "a button message needs 1 to 3 buttons"
        ids = []
        for b in buttons:
            if (not isinstance(b, (list, tuple)) or len(b) != 2 or not isinstance(b[0], str)
                    or not _BUTTON_ID_RE.fullmatch(b[0]) or not isinstance(b[1], str) or not 1 <= len(b[1]) <= 20
                    or any(ord(c) < 32 or ord(c) == 127 for c in b[1])):
                return "a button has a bad id or title"
            ids.append(b[0])
        if len(set(ids)) != len(ids):
            return "button ids must be unique"
    return None


def _payload(to: str, kind: str, body: str, buttons) -> dict:
    base = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to}
    if kind == "text":
        return base | {"type": "text", "text": {"body": body}}
    return base | {"type": "interactive", "interactive": {"type": "button", "body": {"text": body}, "action": {
        "buttons": [{"type": "reply", "reply": {"id": i, "title": t}} for i, t in buttons]}}}


def _send(to, kind: str, body, buttons=(), *, client: httpx.Client | None = None) -> dict:
    """Validate, then dry run or one live POST. Never raises for a send outcome: returns the logged entry.
    Hosted mode: raises HostedOperationRefused before anything is recorded or sent (one business number and one
    process-wide simulated outbox cannot be shared by workspaces)."""
    refuse_in_hosted("WhatsApp sending")
    ids = _button_ids(buttons) if kind == "buttons" else ()
    mode = outbound_mode()
    if mode != "cloud":  # manual or misconfigured: never a dry run that looks like a send, never a Meta call
        return _record(to, kind, ids, "failed", reason="automatic WhatsApp sending is off (manual outbound mode)"
                       if mode == "manual" else "WHATSAPP_OUTBOUND_MODE is not valid: nothing is sent")
    problem = _check_message(to, kind, body, buttons)
    if problem:
        return _record(to, kind, ids, "failed", reason=problem)
    if is_dry_run():
        print(f"[DRY RUN] WhatsApp {kind} to {mask_phone(to)} not sent")  # never the body: it may be a quote
        pairs = tuple((i, t) for i, t in buttons) if kind == "buttons" else ()  # validated above
        return _record(to, kind, ids, "dry_run", body=body, buttons=pairs)
    token, phone_id = os.getenv("WHATSAPP_TOKEN", ""), os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
    if not token:
        return _record(to, kind, ids, "failed", reason="WHATSAPP_TOKEN is not set")
    if not _PHONE_NUMBER_ID_RE.fullmatch(phone_id):
        return _record(to, kind, ids, "failed", reason="WHATSAPP_PHONE_NUMBER_ID is not valid")
    try:
        base = _graph_base()  # T2.1: https, graph.facebook.com, port 443, /vNN.N, no credentials
    except MediaError:
        return _record(to, kind, ids, "failed", reason="WHATSAPP_GRAPH_URL is not a trusted Graph API address")
    own = client is None
    try:
        client = client or httpx.Client(timeout=MEDIA_TIMEOUT, follow_redirects=False)
    except Exception:  # noqa: BLE001 - nothing was sent
        return _record(to, kind, ids, "failed", reason="the HTTP client could not be created (not sent)")
    try:
        status, message_id, reason = _post(client, f"{base}/{phone_id}/messages", token, _payload(to, kind, body, buttons))
    finally:
        if own:
            _quietly_close(client)  # cleanup never changes the outcome
    return _record(to, kind, ids, status, message_id=message_id, reason=reason)


_MAYBE = "the message may or may not have been delivered"


def _quietly_close(thing) -> None:
    try:
        thing.close()
    except Exception:  # noqa: BLE001
        log.warning("whatsapp send cleanup failed (outcome unchanged)")


def _post(client: httpx.Client, url: str, token: str, payload: dict) -> tuple[str, str | None, str | None]:
    """Exactly one POST. (status, message id, reason). Never raises, never chains an exception (they can hold the
    URL or body). Building the request cannot send anything: a failure there is "failed". Once sending starts, only
    a refused connection or an explicit HTTP rejection is "failed"; anything else unexpected is "unknown"."""
    try:
        request = client.build_request("POST", url, headers=_headers(token), json=payload, timeout=MEDIA_TIMEOUT)
    except Exception:  # noqa: BLE001 - bad URL, unencodable body: nothing left this process
        return "failed", None, "the request could not be built (not sent)"
    try:
        response = client.send(request, stream=True, follow_redirects=False)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        return "failed", None, "could not connect to WhatsApp (not sent)"
    except httpx.TimeoutException:
        return "unknown", None, f"timed out: {_MAYBE}"
    except Exception:  # noqa: BLE001 - the request may have reached Meta
        return "unknown", None, f"the request failed while sending: {_MAYBE}"
    try:
        outcome = _outcome(response)
    except Exception:  # noqa: BLE001 - e.g. a read error or timeout on the response body
        outcome = ("unknown", None, f"the response could not be read: {_MAYBE}")
    _quietly_close(response)
    return outcome


def _outcome(r: httpx.Response) -> tuple[str, str | None, str | None]:
    code = r.status_code
    if 200 <= code < 300:
        # A complete response with a message id is Meta's acceptance, even if closing the stream fails afterwards
        # (httpx closes it at the end of the read); a partial or unreadable body leaves the outcome unknown.
        got = bytearray()
        try:
            _read_body(r, "send response", MAX_SEND_RESPONSE_BYTES, into=got)
        except Exception:  # noqa: BLE001 - judged on what arrived
            pass
        try:
            data = json.loads(bytes(got)) if len(got) <= MAX_SEND_RESPONSE_BYTES else None
        except (ValueError, RecursionError):
            data = None
        mid = _message_id(data)
        return ("sent", mid, None) if mid else ("unknown", None, f"HTTP {code} without a message id: {_MAYBE}")
    if 300 <= code < 400:
        return "failed", None, f"refused a redirect (HTTP {code})"
    if code >= 500:
        return "unknown", None, f"HTTP {code}: {_MAYBE}"
    return "failed", None, f"HTTP {code}"


def _message_id(data) -> str | None:
    msgs = data.get("messages") if isinstance(data, dict) else None
    first = msgs[0] if isinstance(msgs, list) and msgs else None
    mid = first.get("id") if isinstance(first, dict) else None
    return mid if isinstance(mid, str) and _WAMID_RE.fullmatch(mid) else None


def _result(entry: dict) -> dict:
    if entry["status"] == "dry_run":
        return {"dry_run": True}
    if entry["status"] == "sent":
        return {"status": "sent", "message_id": entry["message_id"]}
    raise OutboundError(f"WhatsApp {entry['kind']} {entry['status']}: {entry['reason']}", entry["status"])


def send_text(to_phone: str, body: str, *, client: httpx.Client | None = None) -> dict:
    """Plain text (inside the 24-hour window). {"dry_run": True}, or {"status": "sent", "message_id"} once Meta
    accepted it; raises OutboundError when it failed or the outcome is unknown (never retried)."""
    return _result(_send(to_phone, "text", body, client=client))


def send_buttons(to_phone: str, body: str, buttons, *, client: httpx.Client | None = None) -> dict:
    """Interactive reply buttons: [(id, title)], 1-3 buttons, title <= 20 chars, ids from the fixed set
    (confirm_rate:, approve:, reject:). Same results as send_text."""
    return _result(_send(to_phone, "buttons", body, list(buttons) if isinstance(buttons, (list, tuple)) else buttons,
                         client=client))


# ---------------------------------------------------------------- owner notifications after a run (T2.2)
def deliver_run_notifications(store, owner_texts, staged_rates, approvals) -> list[dict]:
    """Send one run's news to OWNER_PHONE: its owner messages (in order), a read-back with a Confirm button for each
    rate it staged that still awaits confirmation, and each approval it created that is still pending, with its exact
    preview. Each item is independent: a failure is logged and the rest still go. Business state is never changed."""
    refuse_in_hosted("owner WhatsApp notifications")
    try:
        owner = store.settings().owner_phone
    except Exception:  # noqa: BLE001 - a broken store must not break delivery bookkeeping
        owner = ""
    if outbound_mode() != "cloud":
        # Manual (or misconfigured) mode: nothing goes to WhatsApp, the owner included. The owner reads the same
        # news on the dashboard: the owner outbox (GET /owner/outbox, already stored by notify_owner), rates
        # awaiting confirmation (GET /rates) and pending approvals (GET /approvals). Recorded as skipped, no body.
        reason = "manual outbound mode: the owner reads this on the dashboard"
        return [_record(owner, "text", (), "skipped", reason=reason)
                for _ in range(len(owner_texts) + len(staged_rates) + len(approvals))]
    items = [("text", t, ()) for t in owner_texts]
    for r in staged_rates:
        items.append(_safely_build(lambda r=r: _rate_item(store, r)))
    for a in approvals:
        items.append(_safely_build(lambda a=a: _approval_item(store, a)))
    out = []
    for item in items:
        if item is None:
            continue
        kind, body, buttons = item
        ids = _button_ids(buttons)
        if not owner:
            out.append(_record(owner, kind, ids, "skipped", reason="OWNER_PHONE is not set"))
            continue
        try:
            out.append(_send(owner, kind, body, buttons))  # never raises once a POST may have started (_post)
        except Exception as e:  # noqa: BLE001 - so this can only be before sending
            out.append(_record(owner, kind, ids, "failed", reason=f"delivery error before sending ({type(e).__name__})"))
    return out


def _safely_build(build):
    try:
        return build()
    except Exception as e:  # noqa: BLE001
        log.error("owner notification could not be prepared: %s", type(e).__name__)
        return None


def _stored_unconfirmed(store, rate):
    """The store's current record of a staged rate (AgentStore.get_rate) if it still exists and still awaits the
    owner (neither confirmed nor rejected), else None: decided or removed rates get no new read-back."""
    if not rate.id:
        return None
    current = store.get_rate(rate.id)
    if current is None or isinstance(current, FreightRate) != isinstance(rate, FreightRate):
        return None
    return None if current.confirmed_by_owner or current.rejected_by_owner else current


def _day(d) -> str:
    return f"{d.day} {d:%b %Y}"


def _rate_item(store, staged):
    r = _stored_unconfirmed(store, staged)  # current stored data, not the captured copy
    if r is None:
        return None
    party = store.get_party(r.party_id)
    who = party.name if party else r.party_id
    if isinstance(r, FreightRate):
        lines = [f"Freight from {who}: {r.route_from} to {r.route_to}",
                 f"Rs {r.trip_rate} per trip, truck capacity {r.capacity_kg} kg",
                 f"Loading Rs {r.loading}, unloading Rs {r.unloading}, waiting Rs {r.waiting} (0 = none recorded)",
                 "Verbal quote" if r.is_verbal else "Written quote"]
    else:
        # engine.normalise stores every rate before GST (a GST-included quote is converted). Whether GST can be
        # claimed back is not captured from the quote, so it is not stated.
        gst = "GST rate: not given" if r.gst_pct is None else f"GST: {r.gst_pct}% on top of this price"
        if r.basis == Basis.ex_works:
            basis = "Basis: ex-works, " + ("freight: not given" if r.freight_per_kg is None
                                           else f"freight Rs {r.freight_per_kg} per kg")
        else:
            basis = "Basis: delivered"
        lines = [f"{who}: {r.material}", f"Rs {r.rate_per_kg_ex_gst} per kg before GST", gst, basis,
                 f"Loading: Rs {r.loading_per_kg} per kg" if r.loading_per_kg else "Loading: none recorded",
                 f"Payment terms: {r.terms_days} days" if r.terms_days is not None else "Payment terms: not given",
                 # normalise: is_firm = a written quote with an explicit validity date
                 "Firm: yes (written, with a validity date)" if r.is_firm
                 else "Firm: no (not a written quote with a validity date)"]
    valid = f"Valid until {_day(r.valid_until)}" + (" (assumed)" if getattr(r, "validity_assumed", False) else "")
    body = "\n".join([f"Rate to confirm ({r.id})", *lines, valid, "",
                      "Tap Confirm only if every line is right. If anything is wrong, tap Wrong: "
                      "the rate will not be used, and you can reply with the correction."])
    return "buttons", body, [(f"confirm_rate:{r.id}", "Confirm"), (f"reject_rate:{r.id}", "Wrong")]


_ACTION_WORDS = {"send_quote": "Send quote", "send_message": "Send message", "request_rates": "Request rates",
                 "award_order": "Award order"}


def _approval_item(store, captured):
    # Everything comes from the store's current record (status, recipient, action, preview, id), never from the
    # captured object; missing or no longer pending -> nothing is sent.
    a = store.get_approval(captured.id)
    if a is None or a.status != ApprovalStatus.pending:
        return None
    party = store.get_party(a.to_party_id) if a.to_party_id else None
    head = f"Approval needed ({a.id}): {_ACTION_WORDS.get(a.action, a.action)} to {party.name if party else 'nobody on file'}"
    body = f"{head}.\n\nExact message:\n{a.preview_text}\n\nApprove sends it now. Reject sends nothing."
    if len(body) <= BUTTON_BODY_MAX:
        return "buttons", body, [(f"approve:{a.id}", "Approve"), (f"reject:{a.id}", "Reject")]
    # Never split buttons from their preview, never send a cut preview: review the whole text on the dashboard.
    return "text", f"{head}. The message is too long to approve on WhatsApp: review it on the dashboard.", ()
