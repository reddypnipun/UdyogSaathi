"""Guardrails enforced in CODE, not in the prompt. OWNER: Nipun.

G1  tool allowlist per event kind (a supplier message can never trigger a quote)
G2  schema validation of every tool input            (registry.run)
G3  approval gate: external side effects only via ApprovalRequest   (action_tools + here)
G4  only the owner can be messaged without approval   (action_tools.notify_owner)
G5  never draft a quote below the walk-away price     (here, uses engine.is_price_allowed)
G6  number provenance: every number in owner text came from a tool result or the input
G7  leak check: outbound text to a non-owner never contains floor/walk-away/cost/margin
    (check_outbound: strict; check_outbound_fields: same, with exact public template fields exempt, T3.2)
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


def _leak_word(text: str) -> Optional[Block]:
    low = text.lower()
    for w in LEAK_WORDS:
        if w in low:
            return Block("G7", f"outbound text mentions '{w}'")
    return None


def _written_numbers(text: str) -> list[tuple[int, int, Decimal, int]]:
    """(start, end, value, decimals as written) for every number in the text."""
    out = []
    for m in _NUM.finditer(text or ""):
        try:
            out.append((m.start(), m.end(), Decimal(m.group(0).replace(",", "")), len(m.group(2) or "")))
        except InvalidOperation:
            pass
    return out


def _contains_secret(written: list[tuple[int, int, Decimal, int]], secret_values, small_too: bool = False) -> bool:
    """small_too=False (check_outbound): numbers <= 31 are never compared (dates, counts in free text).
    small_too=True (check_outbound_fields): every number is compared; a zero secret is skipped (it reveals nothing)."""
    for v in secret_values:
        v = Decimal(v)
        if small_too and v == 0:
            continue
        # catches the exact value and any rounding of it: 119.27, 119.3, 119
        if any((small_too or n > 31) and n == v.quantize(Decimal(1).scaleb(-d), rounding=ROUND_HALF_UP)
               for _, _, n, d in written):
            return True
    return False


def check_outbound(text: str, secret_values: list[Decimal]) -> Optional[Block]:
    """G7. For ANY text that leaves to a non-owner. Templates should already pass this."""
    block = _leak_word(text)
    if block:
        return block
    # (value, decimals as written): "120.00" keeps 2 decimals so 119.50 never matches it
    if _contains_secret(_written_numbers(text), secret_values):
        return Block("G7", "outbound text contains an internal cost/floor value")
    return None


_PUBLIC_VALUE = re.compile(r"[0-9][0-9,.\-]*")  # a number or a date, nothing else can be a public field


def check_outbound_fields(text: str, secret_values: list[Decimal], public_spans) -> Optional[Block]:
    """G7 for a message rendered from a fixed template (T3.2, approved by Nipun). public_spans: (start, end, value)
    for each field whose value the caller rendered from trusted data and may show to this recipient (a buyer's own
    quantity, the selling price, the validity date). A number is exempt only when it lies wholly inside such a span,
    at that exact position; the same number anywhere else is checked as usual. Leak words are checked on the whole
    text. A span that is not a list of (int, int, str), does not match the text, splits or covers more than a
    number/date, or overlaps another span means the metadata cannot be trusted: blocked, never a silent pass.
    Outside the spans every number is compared with the secrets, including numbers of 31 or less.
    Callers that pass no spans should use check_outbound (strict, unchanged)."""
    if not isinstance(text, str):
        return Block("G7", "outbound text is not text")
    block = _leak_word(text)
    if block:
        return block
    bad = Block("G7", "public field metadata does not match the message; nothing is exempt")
    if not isinstance(public_spans, (list, tuple)):
        return bad
    spans = []
    for sp in public_spans:
        if not isinstance(sp, (list, tuple)) or len(sp) != 3:
            return bad
        start, end, value = sp
        if (isinstance(start, bool) or isinstance(end, bool) or not isinstance(start, int)
                or not isinstance(end, int) or not isinstance(value, str)):
            return bad
        if not 0 <= start < end <= len(text) or text[start:end] != value or not _PUBLIC_VALUE.fullmatch(value):
            return bad
        spans.append((start, end))
    spans.sort()
    if any(a_end > b_start for (_, a_end), (b_start, _) in zip(spans, spans[1:])):
        return bad
    checked = []
    for item in _written_numbers(text):
        n_start, n_end = item[0], item[1]
        inside = any(s <= n_start and n_end <= e for s, e in spans)
        if not inside and any(n_start < e and s < n_end for s, e in spans):
            return bad  # a span cuts a number in two
        if not inside:
            checked.append(item)
    # Unlike check_outbound, small numbers count too (a 15% margin, a Rs 17.89 profit): the only numbers a fixed
    # template legitimately writes are its public fields, and those are exempt by position above.
    if _contains_secret(checked, secret_values, small_too=True):
        return Block("G7", "outbound text contains an internal cost/floor value")
    return None
