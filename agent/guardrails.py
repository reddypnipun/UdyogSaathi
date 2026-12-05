"""Guardrails enforced in CODE, not in the prompt. OWNER: Nipun.

G1  tool allowlist per event kind (a supplier message can never trigger a quote)
G2  schema validation of every tool input            (registry.run)
G3  approval gate: external side effects only via ApprovalRequest   (action_tools + here)
G4  only the owner can be messaged without approval   (action_tools.notify_owner)
G5  never draft a quote below the walk-away price     (here, uses engine.is_price_allowed)
G6  number provenance: every number in owner text came from a tool result or the input
G7  leak check: outbound text to a non-owner never contains floor/walk-away/cost/margin
G8  stale rates block a quote                          (here)
G9  budgets: max steps and tokens per run              (loop.py reads these)
G10 untrusted input is wrapped and treated as data     (memory.py + system prompt);
    extract tools read only the current message          (here: check_read_source)
G11 unknown stays unknown: Missing -> ask the owner    (engine + tools)
G12 every extracted rate is unconfirmed until the owner confirms the read-back (api webhook)
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Optional

from shared.models import EventKind

MAX_STEPS = 8
MAX_TOKENS_PER_RUN = 120_000

READ = ["transcribe_voice", "extract_quote", "extract_enquiry"]
BOOK = ["stage_rate", "lookup_rates", "get_party_profile", "remember_note", "create_enquiry"]
MATH = ["cost_enquiry", "price_check"]
ACT = ["notify_owner", "draft_quote", "request_rates"]
MARKET = ["market_price"]  # read-only benchmark; not offered on supplier/transporter/buyer messages

ALLOWLIST: dict[str, list[str]] = {
    # supplier/transporter/buyer messages: read and file, tell the owner. Buyers may get a DRAFT quote.
    "inbound_message:supplier": READ[:2] + ["stage_rate", "lookup_rates", "get_party_profile", "remember_note", "notify_owner"],
    "inbound_message:transporter": READ[:2] + ["stage_rate", "lookup_rates", "get_party_profile", "remember_note", "notify_owner"],
    "inbound_message:buyer": ["transcribe_voice", "extract_enquiry", "create_enquiry", "get_party_profile"] + MATH + ["notify_owner", "draft_quote"],
    "inbound_message:unknown": ["notify_owner"],
    EventKind.owner_message.value: READ + BOOK + MATH + MARKET + ACT,
    EventKind.enquiry_created.value: ["lookup_rates", "get_party_profile"] + MATH + MARKET + ["notify_owner", "draft_quote", "request_rates"],
    EventKind.approval_decided.value: ["notify_owner", "remember_note"],
    EventKind.schedule_tick.value: ["lookup_rates"] + MARKET + ["notify_owner", "request_rates"],
}


def allowed_tools(event_kind: str, party_type: Optional[str]) -> list[str]:
    key = f"{event_kind}:{party_type or 'unknown'}" if event_kind == EventKind.inbound_message.value else event_kind
    return ALLOWLIST.get(key, ["notify_owner"])


@dataclass
class Block:
    guardrail: str
    reason: str  # shown to the model as the tool error AND in the trace viewer


def before_tool(name: str, args: dict, allowed: list[str]) -> Optional[Block]:
    if name not in allowed:
        return Block("G1", f"tool '{name}' is not allowed for this kind of event")
    return None


READ_TEXT_TOOLS = ("extract_quote", "extract_enquiry")


def _squash(text: str) -> str:
    return " ".join((text or "").lower().split())


def check_read_source(name: str, args: dict, event_text: Optional[str], transcripts: tuple = ()) -> Optional[Block]:
    """G10 (data source): an extract tool may only read the message being handled (its text or a voice transcript
    from this run), not an older message from the context. Found live: on an injection message with no rate in it,
    the model re-extracted Sharma's previous voice note and staged it again as a new rate.
    Loop wiring (Pallavi, agent/loop.py): call this next to before_tool with ctx.event.text and the transcripts
    returned by transcribe_voice in this run."""
    if name not in READ_TEXT_TOOLS:
        return None
    sources = [_squash(t) for t in (event_text, *transcripts) if t]
    if not sources:
        return None  # nothing to compare with (e.g. a dashboard event); the allowlist still applies
    wanted = _squash(args.get("text", ""))
    if wanted and any(wanted in src for src in sources):
        return None
    return Block("G10", "extract only the message being handled now; this text is not in it")


def check_quote(result, price: Decimal) -> Optional[Block]:
    """G5 + G8, called by action_tools.draft_quote before creating the approval."""
    from engine import is_price_allowed
    if result.stale_rate_ids:
        return Block("G8", f"rates {result.stale_rate_ids} are stale; ask for fresh rates first")
    if not is_price_allowed(result, price):
        return Block("G5", "price is below the walk-away price; tell the owner, do not quote it")
    return None


_NUM = re.compile(r"(?<![\w.])(\d{1,3}(?:,\d{2,3})+|\d+)(?:\.(\d+))?")


def numbers_in(text: str) -> set[Decimal]:
    out = set()
    for m in _NUM.finditer(text or ""):
        try:
            n = Decimal(m.group(0).replace(",", ""))
            out.add(n.normalize())
        except InvalidOperation:
            pass
    return out


def _decimals(n: Decimal) -> int:
    return max(0, -n.as_tuple().exponent)


def _same_number(written: Decimal, value: Decimal) -> bool:
    """True if `written` is `value`, or `value` rounded to as many decimals as `written` shows
    (119.27 -> "119.3" or "119"), or the same for value*100 (a fraction 0.155 written as "15.5%")."""
    value = Decimal(value)
    d = _decimals(written)
    for v in (value, value * 100):
        if v.normalize() == written or v.quantize(Decimal(1).scaleb(-d), rounding=ROUND_HALF_UP).normalize() == written:
            return True
    return False


def check_provenance(text: str, seen: set) -> Optional[Block]:
    """G6. Small integers (<=31) are allowed: dates, counts, list numbers. A number may be a tool number rounded
    to fewer decimals, or a tool fraction shown as a percentage (0.1552 -> 15.5%)."""
    unknown = [n for n in numbers_in(text) if n > 31 and not any(_same_number(n, v) for v in seen)]
    if unknown:
        return Block("G6", f"numbers {sorted(map(str, unknown))} did not come from any tool result; "
                           "only state numbers returned by tools")
    return None


LEAK_WORDS = ("floor", "walk-away", "walk away", "walkaway", "margin", "worst", "cost price", "our cost")


def check_outbound(text: str, secret_values: list[Decimal]) -> Optional[Block]:
    """G7. For ANY text that leaves to a non-owner. Templates should already pass this."""
    low = text.lower()
    for w in LEAK_WORDS:
        if w in low:
            return Block("G7", f"outbound text mentions '{w}'")
    written = []  # (value, decimals as written): "120.00" keeps 2 decimals so 119.50 never matches it
    for m in _NUM.finditer(text or ""):
        try:
            written.append((Decimal(m.group(0).replace(",", "")), len(m.group(2) or "")))
        except InvalidOperation:
            pass
    for v in secret_values:
        v = Decimal(v)
        # catches the exact value and any rounding of it: 119.27, 119.3, 119
        if any(n > 31 and n == v.quantize(Decimal(1).scaleb(-d), rounding=ROUND_HALF_UP) for n, d in written):
            return Block("G7", "outbound text contains an internal cost/floor value")
    return None
