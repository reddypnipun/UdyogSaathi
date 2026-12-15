"""Bounded, workspace-authorized provider reads for the public hosted demo."""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from api import workspace_context as wc

router = APIRouter()
log = logging.getLogger(__name__)
_lock = threading.Lock()
_day = ""
_voice_total = 0
_voice_by_user: dict[str, int] = {}
_market_refreshes = 0
_market_result: tuple[float, dict] | None = None
VOICE_LIMIT = 16 * 1024 * 1024  # the original assisted WhatsApp voice-note bound
VOICE_MIMES = {"audio/ogg", "audio/opus", "audio/mpeg", "audio/mp3", "audio/mp4", "audio/m4a", "audio/x-m4a", "audio/wav", "audio/x-wav", "audio/webm"}


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _roll_day() -> None:
    global _day, _voice_total, _market_refreshes
    today = _today()
    if _day != today:
        _day, _voice_total, _market_refreshes = today, 0, 0
        _voice_by_user.clear()


@router.get("/hosted/provider-capabilities")
def provider_capabilities():
    """Workspace-scoped switches only; no key, quota or provider request is exposed."""
    if not wc.is_hosted():
        raise HTTPException(404)
    wc.require_scope()
    return {"real_agent": os.getenv("USE_FAKE_LLM") != "1" and bool(os.getenv("GEMINI_API_KEY")),
            "voice_transcription": os.getenv("STT_PROVIDER") == "groq" and bool(os.getenv("STT_API_KEY")),
            "market_benchmark": bool(os.getenv("COMMODITY_PRICE_API_KEY"))}


@router.post("/hosted/voice/transcribe")
async def transcribe(request: Request):
    """Owner voice instruction -> reviewable transcript; submitting an agent job remains a separate action."""
    if not wc.is_hosted() or os.getenv("STT_PROVIDER") != "groq" or not os.getenv("STT_API_KEY"):
        raise HTTPException(503, "voice transcription is unavailable")
    scope = wc.require_scope()
    if scope.principal is None:
        raise HTTPException(403)
    mime = request.headers.get("content-type", "").split(";", 1)[0].lower().strip()
    if mime not in VOICE_MIMES:
        raise HTTPException(415, "unsupported audio format")
    try:
        length = int(request.headers.get("content-length") or 0)
    except ValueError:
        raise HTTPException(400, "invalid content length") from None
    if length > VOICE_LIMIT:
        raise HTTPException(413, "voice note is too large")
    audio = bytearray()
    async for chunk in request.stream():
        audio.extend(chunk)
        if len(audio) > VOICE_LIMIT:
            raise HTTPException(413, "voice note is too large")
    if not audio:
        raise HTTPException(422, "voice note is empty")
    from api.assisted import audio_format
    ext = audio_format(audio[:16])
    if ext is None:
        raise HTTPException(415, "unsupported audio file")
    global _voice_total
    with _lock:
        _roll_day()
        user = scope.principal.user_id
        if _voice_total >= 30 or _voice_by_user.get(user, 0) >= 3:
            raise HTTPException(429, "voice transcription limit reached for today")
        _voice_total += 1  # count before provider call, including failure
        _voice_by_user[user] = _voice_by_user.get(user, 0) + 1
    from agent.stt import transcribe_groq
    try:
        result = await run_in_threadpool(transcribe_groq, bytes(audio), f"voice.{ext}")
    except Exception as exc:  # never expose provider response or credential
        log.warning("hosted transcription failed (%s)", type(exc).__name__)
        raise HTTPException(502, "voice transcription failed") from None
    transcript = result.get("transcript", "").strip()
    if not transcript:
        raise HTTPException(422, "no speech was recognized")
    return {"transcript": transcript, "language": result.get("language", "auto"), "source": "owner_uploaded_voice", "review_required": True}


@router.get("/hosted/market")
async def market(request: Request):
    """One cached steel benchmark for all workspaces; never a costing input."""
    if not wc.is_hosted() or not os.getenv("COMMODITY_PRICE_API_KEY"):
        raise HTTPException(503, "market benchmark is unavailable")
    wc.require_scope()
    return await run_in_threadpool(_market_benchmark)


def _market_benchmark():
    import time
    global _market_refreshes, _market_result
    with _lock:
        _roll_day()
        if _market_result and time.monotonic() - _market_result[0] < 3600:
            return _market_result[1]
        if _market_refreshes >= 20:
            raise HTTPException(429, "market refresh limit reached for today")
        _market_refreshes += 1  # reserve before the external call
        from agent.tools.market_tools import MarketIn, market_price
        try:
            result = market_price(MarketIn(symbol="HRC-STEEL"), None)
        except Exception as exc:
            log.warning("hosted market lookup failed (%s)", type(exc).__name__)
            raise HTTPException(502, "market benchmark unavailable") from None
        if not result.ok:
            raise HTTPException(503, "market benchmark unavailable")
        _market_result = (time.monotonic(), result.data)
        return result.data
