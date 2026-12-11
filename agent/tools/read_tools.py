"""Read tools: turn messy input into strict JSON. OWNER: Pallavi.

The LLM is used here ONLY to read. It returns QuoteDraft / EnquiryRead, never a computed number:
an enquiry's deadline comes back as what was said (a calendar day/month/year, a weekday, or a number of days),
and code turns it into a date from the message date (deadline_from_read).
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from decimal import Decimal
from typing import Literal, Optional
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from agent.registry import ToolContext, ToolSpec
from shared.models import Channel, EnquiryDraft, QuoteDraft, RawInput, ToolResult

log = logging.getLogger(__name__)
PROMPTS = Path(__file__).parent.parent / "prompts"
IST = ZoneInfo("Asia/Kolkata")


class TranscribeIn(BaseModel):
    raw_input_id: str = Field(description="id of the voice-note RawInput")


class ExtractIn(BaseModel):
    text: str = Field(description="the message text or voice transcript, exactly as received")
    party_kind: str = Field(description="'supplier' or 'transporter' (from the FROM line)")


class ExtractEnquiryIn(BaseModel):
    text: str


class EnquiryRead(BaseModel):
    """What the extract model fills for a buyer enquiry: EnquiryDraft's fields, but the deadline as it was said:
    a calendar date (day, month, year if given), a weekday, or a number of days. deadline_from_read() turns it into
    EnquiryDraft.deadline from the message date, in code. The date fields have no bounds: a bad value becomes an
    unknown deadline in code instead of failing the whole extraction.
    Found live: "10 din mein" came back deadline null (the model had no date to count from)."""
    product: Optional[str] = None
    qty: Optional[int] = None
    spec: Optional[str] = None
    deadline_days: Optional[int] = Field(default=None, ge=0, le=366, description=(
        "days the buyer gave to deliver, counted from the message: '10 din mein' 10, 'ek hafte mein' 7, "
        "'within 2 weeks' 14. Null if no number of days or weeks was said."))
    deadline_day: Optional[int] = Field(default=None, description=(
        "day of the month of a calendar date the buyer wrote: '15 Dec' 15, '15/12' 15 (day first, Indian style)"))
    deadline_month: Optional[int] = Field(default=None, description=(
        "month number of that calendar date: '15 Dec' 12, '15/12' 12, '3 January' 1"))
    deadline_year: Optional[int] = Field(default=None, description=(
        "year of that calendar date, only if written: '15/12/2026' 2026, '15 Dec' null"))
    deadline_weekday: Optional[Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday",
                                       "sunday"]] = Field(default=None, description=(
        "weekday the buyer wants it by: 'Friday tak' / 'शुक्रवार तक' / 'by Friday' friday"))
    place: Optional[str] = None
    freight_payer: Optional[Literal["seller", "buyer"]] = None
    buyer_price: Optional[Decimal] = None  # per piece, if the buyer named one
    missing_fields: list[str] = Field(default_factory=list)


def _download_media(media_id: str) -> tuple[bytes, str]:
    """api.whatsapp.download_media(media_id) -> (bytes, mime). Tarang owns it; looked up at call time."""
    from api import whatsapp
    download = getattr(whatsapp, "download_media", None)
    if download is None:
        raise RuntimeError("api.whatsapp.download_media is not wired yet")
    return download(media_id)


def _save_transcript(store, raw: RawInput, transcript: str) -> None:
    """Put the transcript on the RawInput. get_raw_input returns the stored object in InMemoryStore, so setting
    the field is enough there; a store with save_raw_input (not yet in the AgentStore contract) persists it."""
    raw.text = transcript
    save = getattr(store, "save_raw_input", None)
    if callable(save):
        save(raw)


def transcribe_voice(args: TranscribeIn, ctx: ToolContext) -> ToolResult:
    """Voice note -> text: download the WhatsApp audio, run STT, keep the transcript on the RawInput.
    Every failure is a short ok=False error so the agent tells the owner; it never raises into the loop."""
    from agent import stt
    raw = ctx.store.get_raw_input(args.raw_input_id)
    if raw is None:
        return ToolResult(ok=False, error=f"voice note {args.raw_input_id} not found")
    if raw.text:
        return ToolResult(ok=True, data={"transcript": raw.text, "language": "auto"})
    if not raw.media_id:
        return ToolResult(ok=False, error="this message has no text and no audio to transcribe")
    try:
        audio, mime = _download_media(raw.media_id)
    except Exception as e:  # network, expired media id, not wired
        log.warning("voice download failed for %s: %s", raw.id, type(e).__name__)
        return ToolResult(ok=False, error="could not download the voice note from WhatsApp; ask the owner to listen to it")
    try:
        out = stt.transcribe_bytes(audio, mime, media_id=raw.media_id)
    except Exception as e:  # provider error, missing key; messages never carry the key
        log.warning("speech-to-text failed for %s: %s", raw.id, type(e).__name__)
        return ToolResult(ok=False, error="speech-to-text failed; ask the owner to listen to the voice note")
    transcript = (out.get("transcript") or "").strip()
    if not transcript:
        return ToolResult(ok=False, error="no speech found in the voice note; ask the owner to listen to it")
    _save_transcript(ctx.store, raw, transcript)
    return ToolResult(ok=True, data={"transcript": transcript, "language": out.get("language", "auto")})


def message_date(ctx: ToolContext) -> Optional[date]:
    """The day the message arrived (India time), so the prompt can turn "Friday tak" into a date.
    RawInput.received_at if the event has one, else the event's created_at. None if neither is known."""
    when: Optional[datetime] = None
    raw_id = getattr(ctx.event, "raw_input_id", None)
    store = getattr(ctx, "store", None)
    if raw_id and store is not None:
        raw = store.get_raw_input(raw_id)
        when = raw.received_at if raw else None
    when = when or getattr(ctx.event, "created_at", None)
    if when is None:
        return None
    return (when.astimezone(IST) if when.tzinfo else when).date()


# Channels whose message was WRITTEN by the sender. An allow-list, so anything else (voice, manual_voice, and any
# channel added later) counts as spoken: it fails safe, never turning a spoken rate into a firm written quote.
WRITTEN_CHANNELS = frozenset({Channel.text, Channel.photo, Channel.dashboard, Channel.simulate, Channel.manual_text})


def is_written(ctx: ToolContext) -> Optional[bool]:
    """Whether the message being handled was written (text, photo, dashboard, simulate, manual_text) or spoken (voice,
    manual_voice, anything else), from its RawInput channel. None if the event has no stored message: then the extract
    model's value stays. The extract model only sees the text, so it cannot know; found live: a voice transcript came
    back is_written=true. An owner-confirmed transcript is still not a written commitment from the sender."""
    raw_id = getattr(ctx.event, "raw_input_id", None)
    store = getattr(ctx, "store", None)
    raw = store.get_raw_input(raw_id) if raw_id and store is not None else None
    if raw is None:
        return None
    return raw.channel in WRITTEN_CHANNELS


def quote_input(party_kind: str, text: str, msg_date: Optional[date]) -> str:
    """The exact text given to the extract model: header lines, a blank line, then the message."""
    head = f"party_kind: {party_kind}"
    if msg_date:
        head += f"\nmessage date: {msg_date.isoformat()} ({msg_date.strftime('%A')})"
    return f"{head}\n\n{text}"


def extract_quote(args: ExtractIn, ctx: ToolContext) -> ToolResult:
    system = (PROMPTS / "extract_quote.md").read_text(encoding="utf-8")
    draft: QuoteDraft = ctx.llm.extract(QuoteDraft, system,
                                        quote_input(args.party_kind, args.text, message_date(ctx)))
    draft.raw_input_id = ctx.event.raw_input_id
    if (written := is_written(ctx)) is not None:
        draft.is_written = written
    # Deterministic completeness check (never trust the model to list what it missed)
    required = ["material", "rate", "unit", "basis"] if draft.party_kind == "supplier" else ["rate", "route_to"]
    missing = sorted(set(draft.missing_fields) | {f for f in required if getattr(draft, f) in (None, "")})
    if draft.party_kind == "supplier" and draft.gst_mode.value == "unknown":
        missing = sorted(set(missing) | {"gst_mode"})
    draft.missing_fields = missing
    return ToolResult(ok=True, data=draft.model_dump(mode="json"),
                      ask_owner=("Missing: " + ", ".join(missing)) if missing else None)


def deadline_from_days(days: Optional[int], msg_date: Optional[date]) -> Optional[date]:
    """'10 din mein' on 2026-12-08 -> 2026-12-18. None when either is unknown (never today's date as a guess)."""
    if days is None or msg_date is None:
        return None
    return msg_date + timedelta(days=days)


WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
DEADLINE_READ = ("deadline_days", "deadline_day", "deadline_month", "deadline_year", "deadline_weekday")


def deadline_from_date(day, month, year, msg_date: Optional[date]) -> Optional[date]:
    """An explicit calendar date, as given. Year written: that year. No year: the first such date on or after the
    message date ("15 Dec" on 2026-12-08 -> 2026-12-15, "5 Jan" -> 2027-01-05). No year and no message date, or
    not a real date (31/02): None."""
    if day is None or month is None:
        return None
    try:
        if year is not None:
            return date(int(year), int(month), int(day))
        if msg_date is None:
            return None
        d = date(msg_date.year, int(month), int(day))
        return d if d >= msg_date else date(msg_date.year + 1, int(month), int(day))
    except (TypeError, ValueError, OverflowError):
        return None


def deadline_from_weekday(weekday: Optional[str], msg_date: Optional[date]) -> Optional[date]:
    """'Friday tak' -> the next Friday strictly after the message date (on a Friday: a week later). None when
    either is unknown."""
    if not weekday or msg_date is None or weekday.lower() not in WEEKDAYS:
        return None
    ahead = (WEEKDAYS.index(weekday.lower()) - msg_date.weekday()) % 7
    return msg_date + timedelta(days=ahead or 7)


def deadline_from_read(r: EnquiryRead, msg_date: Optional[date]) -> Optional[date]:
    """The deadline, in code: an explicit calendar date first (as given), else a weekday (next such date), else a
    number of days (from the message date). Nothing usable: None, never a guess."""
    if r.deadline_day is not None or r.deadline_month is not None:
        return deadline_from_date(r.deadline_day, r.deadline_month, r.deadline_year, msg_date)
    if r.deadline_weekday:
        return deadline_from_weekday(r.deadline_weekday, msg_date)
    days = r.deadline_days if r.deadline_days is not None and 0 <= r.deadline_days <= 366 else None
    return deadline_from_days(days, msg_date)


def enquiry_draft(llm, text: str, msg_date: Optional[date]) -> EnquiryDraft:
    """The extract model reads the enquiry (EnquiryRead); code computes the deadline date. run_evals uses this too."""
    system = (PROMPTS / "extract_enquiry.md").read_text(encoding="utf-8")
    r: EnquiryRead = llm.extract(EnquiryRead, system, text)
    return EnquiryDraft(**r.model_dump(exclude=set(DEADLINE_READ)), deadline=deadline_from_read(r, msg_date))


def extract_enquiry(args: ExtractEnquiryIn, ctx: ToolContext) -> ToolResult:
    d = enquiry_draft(ctx.llm, args.text, message_date(ctx))
    missing = sorted(set(d.missing_fields) | {f for f in ("product", "qty", "place") if getattr(d, f) in (None, "")})
    d.missing_fields = missing
    return ToolResult(ok=True, data=d.model_dump(mode="json"))


def register(reg) -> None:
    reg.register(ToolSpec("transcribe_voice",
        "Turn a WhatsApp voice note (Hindi, Hinglish or English) into text. Use it first when the event is a voice note "
        "with no text. Returns {transcript, language} and keeps the transcript on the message. If the audio cannot be "
        "downloaded or understood it returns ok=false with a short error: then tell the owner, never guess what was said.", TranscribeIn, transcribe_voice, owner="Pallavi"))
    reg.register(ToolSpec("extract_quote",
        "Read a supplier or transporter message and return a QuoteDraft: material, rate, unit, GST, basis, validity, "
        "freight details. Fields that were not said are null and listed in missing_fields. It never guesses and does no maths.",
        ExtractIn, extract_quote, owner="Pallavi"))
    reg.register(ToolSpec("extract_enquiry",
        "Read a buyer enquiry and return an EnquiryDraft: product, qty, spec, deadline, place, freight payer, buyer price. "
        "Missing fields are listed, never guessed.", ExtractEnquiryIn, extract_enquiry, owner="Pallavi"))
