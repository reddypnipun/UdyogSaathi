"""Action tools. OWNER: Tarang.

notify_owner: the ONLY message the agent sends without approval, and only to the owner (G4).
draft_quote / request_rates: create an ApprovalRequest with the exact rendered text. They NEVER send.
api/approvals.py sends it after the owner approves (G3).

Refused, with no approval created (T3.2): a quote whose validity (enquiry date + valid_days) is already over on the
event date, a quote with no real buyer or no usable buyer number, a price with fractions of a paisa, a rate request
with no valid recipient or a qty_hint that is not just a quantity. Unknown stays unknown: no "Sir", no invented
quantity.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from pydantic import BaseModel, Field

from agent import guardrails
from agent.registry import ToolContext, ToolSpec
from agent.templates import render
from shared.models import ApprovalRequest, EnquiryResult, PartyType, ToolResult

UNIT_NAME = "Shree Ganesh Fabricators"  # demo unit name; set from settings later (T3.2 Phase B, needs Nipun)
PAISA = Decimal("0.01")
MAX_RATE_REQUESTS = 5
# A number WhatsApp can be sent to: the same rule the send path checks (api.whatsapp._RECIPIENT_RE).
_USABLE_PHONE = re.compile(r"[0-9]{8,15}")
# qty_hint: one positive amount (up to 6 digits, up to 3 decimals) and one unit, nothing else.
_QTY = re.compile(r"(\d{1,6}(?:\.\d{1,3})?)\s*(kg|kgs|tonne|tonnes|ton|tons|MT|quintal|quintals|pcs|pieces)",
                  re.IGNORECASE)
_NO_QTY = ("", "regular order")  # "regular order" is the schema default: it means no quantity was given


class NotifyIn(BaseModel):
    text: str = Field(description="short message to the owner, under 60 words; only numbers that tools returned")


class DraftQuoteIn(BaseModel):
    enquiry_id: str
    price_per_piece: Decimal
    valid_days: int = Field(default=3, ge=1, le=7)


class RequestRatesIn(BaseModel):
    party_ids: list[str]
    material: str
    qty_hint: str = Field(default="regular order", description="e.g. '2 tonne'")


def notify_owner(args: NotifyIn, ctx: ToolContext) -> ToolResult:
    block = guardrails.check_provenance(args.text, ctx.seen_numbers)
    if block:
        return ToolResult(ok=False, error=f"[{block.guardrail}] {block.reason}")
    ctx.store.outbox_owner(args.text, ctx.run_id)
    return ToolResult(ok=True, data={"sent_to": "owner"})


def usable_phone(party) -> bool:
    return isinstance(party.phone, str) and bool(_USABLE_PHONE.fullmatch(party.phone))


def _as_decimal(value) -> Optional[Decimal]:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return d if d.is_finite() else None


def quote_secrets(result: EnquiryResult, quoted_price: Any) -> list[Decimal]:
    """The values G7 protects in a quote, for draft_quote AND api.approvals.decide (one list, one rule): walk-away,
    expected cost, worst cost and the floor price point. A value equal IN AMOUNT to the quoted selling price is
    left out (that price is disclosed on purpose); 119.270 and 119.27 are the same amount. A missing or unreadable
    quoted price leaves nothing out."""
    values = [result.walk_away, result.expected_cost, result.worst_cost]
    values += [pp.price for pp in result.price_points if pp.name == "floor"]
    price = _as_decimal(quoted_price) if quoted_price is not None else None
    return [v for v in values if price is None or Decimal(v) != price]


def _selling_price(price: Decimal) -> tuple[Optional[Decimal], Optional[str]]:
    """The price as an exact amount in paise (119.270 -> 119.27, the same amount), or why it cannot be one.
    Never rounds: 126.725 is refused, not turned into a different price."""
    if not price.is_finite():
        return None, "price_per_piece must be a number"
    try:
        exact = price.quantize(PAISA)
    except InvalidOperation:
        return None, "price_per_piece is too large"
    if exact != price:
        return None, f"price_per_piece {price} has fractions of a paisa; give it in rupees and paise (2 decimals)"
    return exact, None


def draft_quote(args: DraftQuoteIn, ctx: ToolContext) -> ToolResult:
    s = ctx.store
    e, r = s.get_enquiry(args.enquiry_id), s.get_result(args.enquiry_id)
    if not e or not r:
        return ToolResult(ok=False, error="cost_enquiry must run first")
    price, problem = _selling_price(args.price_per_piece)
    if problem:
        return ToolResult(ok=False, error=problem)
    block = guardrails.check_quote(r, price)
    if block:
        return ToolResult(ok=False, error=f"[{block.guardrail}] {block.reason}")
    if not e.buyer_id:
        return ToolResult(ok=False, error="the enquiry has no buyer; ask the owner who the quote is for")
    buyer = s.get_party(e.buyer_id)
    if buyer is None:
        return ToolResult(ok=False, error=f"buyer {e.buyer_id} is not in the party book; ask the owner")
    if buyer.type != PartyType.buyer:
        return ToolResult(ok=False, error=f"party {buyer.id} is a {buyer.type.value}, not a buyer; ask the owner")
    if not usable_phone(buyer):
        return ToolResult(ok=False, error=f"buyer {buyer.id} has no usable WhatsApp number; ask the owner")
    today = ctx.event.created_at.date()  # the event date, as cost_enquiry uses it
    valid_until = e.created_at.date() + timedelta(days=args.valid_days)
    if valid_until < today:
        return ToolResult(ok=False, error=f"a {args.valid_days}-day quote for the enquiry of {e.created_at.date()} "
                                          f"was valid only until {valid_until}; ask the owner how long it is valid")
    text = render("quote_to_buyer", buyer_name=buyer.name, unit_name=UNIT_NAME,
                  product=e.product, qty=e.qty, price=price,
                  basis="delivered" if e.freight_payer == "seller" else "ex-works", valid_until=valid_until)
    leak = guardrails.check_outbound(text, quote_secrets(r, price))
    if leak:
        return ToolResult(ok=False, error=f"[{leak.guardrail}] {leak.reason}")
    a = ApprovalRequest(id=s.new_id("appr"), run_id=ctx.run_id, action="send_quote", to_party_id=buyer.id,
                        # as given ("120", "119.270"): already checked to be the same amount as `price`; the
                        # decision compares amounts, not strings
                        args={"enquiry_id": e.id, "price_per_piece": str(args.price_per_piece),
                              "valid_until": str(valid_until)},
                        preview_text=text, created_at=datetime.now())
    s.add_approval(a)
    return ToolResult(ok=True, data={"status": "pending_owner_approval", "preview": text},
                      pending_approval_id=a.id)


def _quantity(hint: str) -> tuple[Optional[str], Optional[str]]:
    """(quantity as shown, None), (None, None) when no quantity was given, or (None, why it is refused)."""
    h = hint.strip()
    if h.lower() in _NO_QTY:
        return None, None
    m = _QTY.fullmatch(h)
    if not m or Decimal(m.group(1)) <= 0:
        return None, ("qty_hint must be just a positive quantity and a unit, e.g. '2 tonne', '500 kg', '1200 pcs' "
                      "(no names, prices or other text); leave it out if the quantity is not known")
    return f"{m.group(1)} {m.group(2)}", None


def request_rates(args: RequestRatesIn, ctx: ToolContext) -> ToolResult:
    s = ctx.store
    qty, problem = _quantity(args.qty_hint)
    if problem:
        return ToolResult(ok=False, error=problem)
    seen: set[str] = set()
    accepted, skipped, duplicates, over_limit = [], [], [], []
    for pid in args.party_ids:  # unique ids in first order; invalid ones never use up the limit
        if pid in seen:
            if pid not in duplicates:
                duplicates.append(pid)
            continue
        seen.add(pid)
        p = s.get_party(pid)
        if p is None:
            skipped.append({"party_id": pid, "reason": "unknown party"})
        elif p.type not in (PartyType.supplier, PartyType.transporter):
            skipped.append({"party_id": pid, "reason": f"a {p.type.value}, not a supplier or transporter"})
        elif not usable_phone(p):
            skipped.append({"party_id": pid, "reason": "no usable WhatsApp number"})
        elif len(accepted) >= MAX_RATE_REQUESTS:
            over_limit.append(pid)
        else:
            accepted.append(p)
    report = {"skipped": skipped, "duplicates": duplicates, "over_limit": over_limit}
    if not accepted:
        return ToolResult(ok=False, error="no valid supplier/transporter ids", data=report)
    texts = []
    for p in accepted:  # every preview is rendered and checked before any approval exists
        if qty:
            text = render("request_rates", party_name=p.name, material=args.material, qty_hint=qty,
                          unit_name=UNIT_NAME)
        else:
            text = render("request_rates_no_qty", party_name=p.name, material=args.material, unit_name=UNIT_NAME)
        leak = guardrails.check_outbound(text, [])  # G7 word check on the exact text
        if leak:
            return ToolResult(ok=False, error=f"[{leak.guardrail}] {leak.reason}", data=report)
        texts.append((p, text))
    ids = []
    for p, text in texts:
        a = ApprovalRequest(id=s.new_id("appr"), run_id=ctx.run_id, action="request_rates", to_party_id=p.id,
                            args={"material": args.material, "qty_hint": qty}, preview_text=text,
                            created_at=datetime.now())
        ids.append(s.add_approval(a))
    return ToolResult(ok=True, data={"status": "pending_owner_approval", "approvals": ids, **report},
                      pending_approval_id=ids[0])


def register(reg) -> None:
    reg.register(ToolSpec("notify_owner", "Send a short WhatsApp message to the OWNER only (read-backs, questions, "
        "summaries). Every number in it must have come from a tool result.", NotifyIn, notify_owner,
        side_effect="owner_message", owner="Tarang"))
    reg.register(ToolSpec("draft_quote", "Prepare a quote to the buyer at a price per piece. It is NOT sent: it goes "
        "to the owner for approval. Refused below the walk-away price or with stale rates.", DraftQuoteIn,
        draft_quote, side_effect="external", needs_approval=True, owner="Tarang"))
    reg.register(ToolSpec("request_rates", "Prepare fixed-template rate requests to up to 5 suppliers/transporters. "
        "NOT sent until the owner approves.", RequestRatesIn, request_rates, side_effect="external",
        needs_approval=True, owner="Tarang"))
