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
import json
import logging
import os
import re
import threading
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, BackgroundTasks, Request, Response
from fastapi.responses import JSONResponse

from shared.models import AgentEvent, Channel, EventKind, RawInput

log = logging.getLogger(__name__)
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


def _read_body(r: httpx.Response, stage: str, limit: int) -> bytes:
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
    buf = bytearray()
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
