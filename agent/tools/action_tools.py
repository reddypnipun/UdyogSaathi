"""Action tools. OWNER: Tarang.

notify_owner: the ONLY message the agent sends without approval, and only to the owner (G4).
draft_quote / request_rates: create an ApprovalRequest with the exact rendered text. They NEVER send.
api/approvals.py sends it after the owner approves (G3).

Refused, with no approval created (T3.2): a quote whose validity (enquiry date + valid_days) is already over on the
event date, a quote with no real buyer or no usable buyer number, a price with fractions of a paisa, a rate request
with no valid recipient or a qty_hint that is not just a quantity. Unknown stays unknown: no "Sir", no invented
quantity.

Phase B: the business name is configuration, never a made-up default: UNIT_NAME in local execution, the workspace's
bound business identity in workspace execution (agent/business_identity.py; never the environment there). Outbound
text uses only trusted
names: the product as the recipe book names it (find_recipe: case, plural and "MS" forms of a recipe name, no
near-matches) and the material as the owner-confirmed rate book names it (case and spacing only). Free text from the
model or an extraction never reaches a supplier or buyer. G7 uses the full confidential inventory of the costing
(confidential_values) and the field-aware check: only the buyer's quantity, the selling price and the validity date,
at their own place in the template, may contain numbers that equal an internal value.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Optional

from pydantic import BaseModel, Field

from agent import business_identity, guardrails
from agent.registry import ToolContext, ToolSpec
from agent.templates import render, render_fields
from shared.models import ApprovalRequest, EnquiryResult, PartyType, ToolResult

PAISA = Decimal("0.01")
MAX_RATE_REQUESTS = 5
UNIT_NAME_MAX = business_identity.UNIT_NAME_MAX
NAME_MAX = 120  # longest product or material text looked up at all
QUOTE_PUBLIC_FIELDS = ("qty", "price", "valid_until")  # buyer-visible facts in quote_to_buyer
_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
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


def unit_name(store=None) -> tuple[Optional[str], Optional[str]]:
    """(the business name, None) or (None, why it cannot be used). Never a default: a quote or request without it is
    refused. Local execution: UNIT_NAME, read on every use (a fixed configuration takes effect without a restart).
    Workspace execution: the bound business identity only, never the environment (agent/business_identity.py).
    `store`: the store being written to or verified against; a workspace store needs an identity bound for it."""
    return business_identity.current_unit_name(store)


def _as_decimal(value) -> Optional[Decimal]:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return d if d.is_finite() else None


def confidential_values(result: EnquiryResult) -> list[Decimal]:
    """Every internal number of a costing, each amount once (G7 inventory; draft_quote and api.approvals.decide use
    this one list): expected cost (C), worst cost (W), walk-away; each cost line's per-piece value and buffer (as a
    percentage) and the numbers in its label (supplier rates); the floor, suggested and stretch prices (our pricing
    strategy); every price point's profit per piece and margin (as a percentage); the numbers in the owner-facing
    reasons, options and warnings. Not included: the buyer price point's own price (the buyer's number). The
    selling price actually quoted is exempt only in its own field (guardrails.check_outbound_fields)."""
    values = [result.expected_cost, result.worst_cost, result.walk_away]
    for line in result.breakdown:
        values += [line.per_piece, line.buffer_pct, line.buffer_pct * 100, *guardrails.numbers_in(line.label)]
    for pp in result.price_points:
        if pp.name != "buyer":
            values.append(pp.price)
        values += [pp.profit_per_piece, pp.margin_pct, pp.margin_pct * 100]
    for text in result.reasons + result.options + result.warnings:
        values += guardrails.numbers_in(text)
    out: list[Decimal] = []
    for v in values:
        v = abs(Decimal(v))
        if v not in out:
            out.append(v)
    return out


def _short(text: str, n: int = 40) -> str:
    t = " ".join(str(text).split())
    return t if len(t) <= n else t[:n] + "..."


def _canonical_product(store, product: str) -> tuple[Optional[str], Optional[str]]:
    """The recipe book's name for the enquiry's product (math_tools.find_recipe: as written, tidied, singular,
    "MS"/"mild steel" forms; no fuzzy matching), or why it is refused."""
    from agent.tools.math_tools import find_recipe
    recipe = find_recipe(store, product) if isinstance(product, str) and 0 < len(product) <= NAME_MAX else None
    if recipe is None:
        return None, (f"product {_short(product)!r} is not in the recipe book, so it cannot be written in a quote; "
                      "ask the owner which recipe product this enquiry is for")
    return recipe.product, None


def _canonical_material(store, material: str) -> tuple[Optional[str], Optional[str]]:
    """The rate book's name for a material that has at least one OWNER-CONFIRMED rate (case and spacing may
    differ; nothing else), or why it is refused. Unconfirmed or rejected rates do not make a name trusted."""
    m = " ".join((material or "").split())
    confirmed = store.rates_for(m) if 0 < len(m) <= NAME_MAX else []
    if not confirmed:
        return None, (f"material {_short(material)!r} has no owner-confirmed rate in the rate book, so it cannot be "
                      "written in a rate request; ask the owner for the exact material name (a new material needs "
                      "one confirmed rate first)")
    return confirmed[0].material, None


def _quote_buyer(store, e):
    """(buyer party, None) or (None, why): a real buyer with a usable WhatsApp number."""
    if not e.buyer_id:
        return None, "the enquiry has no buyer; ask the owner who the quote is for"
    buyer = store.get_party(e.buyer_id)
    if buyer is None:
        return None, f"buyer {e.buyer_id} is not in the party book; ask the owner"
    if buyer.type != PartyType.buyer:
        return None, f"party {buyer.id} is a {buyer.type.value}, not a buyer; ask the owner"
    if not usable_phone(buyer):
        return None, f"buyer {buyer.id} has no usable WhatsApp number; ask the owner"
    return buyer, None


def _render_quote(store, e, buyer, price: Decimal, valid_until: date, unit: str):
    """(text, public spans, None) or (None, None, why). The one way a quote's text is made, for the draft and for
    the decision-time verification."""
    product, problem = _canonical_product(store, e.product)
    if problem:
        return None, None, problem
    text, spans = render_fields("quote_to_buyer", public=QUOTE_PUBLIC_FIELDS, buyer_name=buyer.name,
                                unit_name=unit, product=product, qty=e.qty, price=price,
                                basis="delivered" if e.freight_payer == "seller" else "ex-works",
                                valid_until=valid_until)
    return text, spans, None


def parse_valid_until(value) -> Optional[date]:
    """A stored quote's validity date: exactly YYYY-MM-DD, or None (missing or unreadable)."""
    if not isinstance(value, str) or not _ISO_DAY.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _verified_quote_spans(store, approval, args: dict, result: EnquiryResult) -> Optional[list]:
    """The public spans of a stored quote preview, ONLY if that preview is exactly the message its trusted data
    renders today (enquiry, buyer, recipe name, UNIT_NAME, and a price at or above the walk-away and a validity
    date read from args). Anything else (older wording, changed data, a price below the walk-away, unreadable args)
    gives None, and check_quote_approval refuses the quote."""
    e = store.get_enquiry(args.get("enquiry_id"))
    if e is None or approval.to_party_id != e.buyer_id:
        return None
    buyer, problem = _quote_buyer(store, e)
    unit, problem2 = unit_name(store)
    price_text, until = args.get("price_per_piece"), parse_valid_until(args.get("valid_until"))
    if problem or problem2 or until is None or not isinstance(price_text, str):
        return None
    given = _as_decimal(price_text)
    price, problem = _selling_price(given) if given is not None else (None, "unreadable")
    if problem or price < result.walk_away:
        return None
    text, spans, problem = _render_quote(store, e, buyer, price, until, unit)
    return spans if not problem and text == approval.preview_text else None


VALID_DAYS = (1, 7)  # DraftQuoteIn.valid_days: a quote is valid 1 to 7 days from its enquiry's date


def check_quote_approval(store, approval, current: Optional[EnquiryResult] = None) -> Optional[guardrails.Block]:
    """Decision-time checks for a send_quote approval, on its exact stored preview. Fails closed.
    - The enquiry's currently saved result must exist (the latest saved costing: a settings change re-costs and
      replaces it, so it is not a drafting-time snapshot); the validity date must be 1-7 days after the enquiry date.
    - `current` (T3.4): the enquiry costed again NOW (current rates, settings and date; the caller computes it,
      writes nothing). G8 (stale rates) and G5 (price at or above the CURRENT walk-away) are checked on it.
    - G7: the preview must be exactly what its trusted data renders (else refused, even with no secret in it), and
      it is checked field-aware against the confidential values of BOTH the stored and the current result."""
    args = approval.args if isinstance(approval.args, dict) else {}
    eid = args.get("enquiry_id")
    result = store.get_result(eid) if isinstance(eid, str) else None
    if result is None:
        return guardrails.Block("G7", "the quote's costing result is missing, so it cannot be checked; "
                                      "draft the quote again")
    e, until = store.get_enquiry(eid), parse_valid_until(args.get("valid_until"))
    if e is None or until is None or not (
            VALID_DAYS[0] <= (until - e.created_at.date()).days <= VALID_DAYS[1]):
        return guardrails.Block("G7", "this quote's validity date is not 1 to 7 days after its enquiry date; "
                                      "it is not sent. Draft the quote again")
    secrets = confidential_values(result)
    price = _as_decimal(args.get("price_per_piece")) if isinstance(args.get("price_per_piece"), str) else None
    if price is None:
        return guardrails.Block("G5", "this quote's price cannot be read; draft the quote again")
    block = guardrails.check_quote(current or result, price)  # G8 stale rates, G5 walk-away (current if given)
    if block:
        when = "with today's rates and settings" if current is not None else "on its stored costing"
        return guardrails.Block(block.guardrail, f"{when}: {block.reason}. The quote is not sent; draft it again")
    if current is not None:
        secrets = secrets + [v for v in confidential_values(current) if v not in secrets]
    spans = _verified_quote_spans(store, approval, args, result)  # the current walk-away is G5 above
    if spans is None:
        return guardrails.Block("G7", "this quote cannot be verified against its enquiry, buyer, product, price "
                                      "and validity (it may be older or its data changed); it is not sent. "
                                      "Draft the quote again")
    return guardrails.check_outbound_fields(approval.preview_text, secrets, spans)


def check_rates_approval(store, approval) -> Optional[guardrails.Block]:
    """Decision-time checks for a request_rates approval (T3.4), on its exact stored preview. Fails closed: the
    recipient must be a supplier or transporter with a usable number; args must be {material, qty_hint} with a
    material that still has an owner-confirmed rate (written as the rate book names it) and a valid quantity or
    null; the preview must be exactly the fixed template rendered from those and the configured UNIT_NAME; then the
    G7 word check. Anything else (older records, changed data) is refused: draft the request again."""
    redraft = "it is not sent. Draft the rate request again"
    args = approval.args if isinstance(approval.args, dict) else {}
    p = store.get_party(approval.to_party_id) if approval.to_party_id else None
    if p is None or p.type not in (PartyType.supplier, PartyType.transporter) or not usable_phone(p):
        return guardrails.Block("G3", f"the recipient is not a supplier or transporter with a usable number; {redraft}")
    material, qty_hint = args.get("material"), args.get("qty_hint")
    if set(args) != {"material", "qty_hint"} or not isinstance(material, str) or \
            not (qty_hint is None or isinstance(qty_hint, str)):
        return guardrails.Block("G7", f"this rate request's stored details cannot be verified; {redraft}")
    canonical, problem = _canonical_material(store, material)
    qty, qty_problem = _quantity(qty_hint) if qty_hint is not None else (None, None)
    unit, unit_problem = unit_name(store)
    if problem or canonical != material or qty_problem or qty != qty_hint:
        return guardrails.Block("G7", f"the material or quantity is no longer valid; {redraft}")
    if unit_problem:
        return guardrails.Block("G7", f"{unit_problem}; {redraft}")
    text = (render("request_rates", party_name=p.name, material=material, qty_hint=qty, unit_name=unit) if qty
            else render("request_rates_no_qty", party_name=p.name, material=material, unit_name=unit))
    if text != approval.preview_text:
        return guardrails.Block("G7", f"this rate request is not exactly the fixed template for its data; {redraft}")
    return guardrails.check_outbound(text, [])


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


class _DryStore:
    """Store view for a dry re-cost inside draft_quote: reads delegate, save_result is captured, not written."""

    def __init__(self, store):
        self._store, self.saved = store, {}

    def save_result(self, result):
        self.saved[result.enquiry_id] = result

    def __getattr__(self, name):
        return getattr(self._store, name)


def _fresh_result(s, enquiry_id: str, ctx: ToolContext):
    """Re-cost the enquiry NOW (today's confirmed rates, GST treatments and settings), dry, through the
    agent's own cost_enquiry tool. Returns (fresh EnquiryResult, None) or (None, refusal). A GST-treatment
    correction, a new/stale rate or a settings change since the stored result was saved therefore cannot
    let a quote proceed on an outdated costing: draft_quote requires the price to clear BOTH the stored
    result's floor (existing behaviour) and the fresh one's, and the fresh result replaces the stored one
    so every later reader (dashboard, price check, approval) agrees with what was drafted."""
    from agent.tools.math_tools import CostIn, cost_enquiry_tool
    from dataclasses import replace as dc_replace
    dry = _DryStore(s)
    res = cost_enquiry_tool(CostIn(enquiry_id=enquiry_id), dc_replace(ctx, store=dry))
    if not res.ok:
        return None, (f"cannot draft a quote on a stale costing: the enquiry cannot be costed now "
                      f"({res.error}); recost it first")
    fresh = dry.saved.get(enquiry_id)
    if fresh is None:
        return None, "cannot draft a quote: the fresh costing returned no result"
    s.save_result(fresh)
    return fresh, None


def draft_quote(args: DraftQuoteIn, ctx: ToolContext) -> ToolResult:
    s = ctx.store
    e, r = s.get_enquiry(args.enquiry_id), s.get_result(args.enquiry_id)
    if not e or not r:
        return ToolResult(ok=False, error="cost_enquiry must run first")
    price, problem = _selling_price(args.price_per_piece)
    if problem:
        return ToolResult(ok=False, error=problem)
    stored_block = guardrails.check_quote(r, price)
    if stored_block:
        return ToolResult(ok=False, error=f"[{stored_block.guardrail}] {stored_block.reason}")
    fresh, stale_problem = _fresh_result(s, e.id, ctx)
    if stale_problem:
        return ToolResult(ok=False, error=stale_problem)
    block = guardrails.check_quote(r, price) or guardrails.check_quote(fresh, price)  # G5/G8 on BOTH
    if block:
        return ToolResult(ok=False, error=f"[{block.guardrail}] {block.reason}")
    unit, problem = unit_name(s)
    if problem:
        return ToolResult(ok=False, error=problem)
    buyer, problem = _quote_buyer(s, e)
    if problem:
        return ToolResult(ok=False, error=problem)
    today = ctx.event.created_at.date()  # the event date, as cost_enquiry uses it
    valid_until = e.created_at.date() + timedelta(days=args.valid_days)
    if valid_until < today:
        return ToolResult(ok=False, error=f"a {args.valid_days}-day quote for the enquiry of {e.created_at.date()} "
                                          f"was valid only until {valid_until}; ask the owner how long it is valid")
    text, spans, problem = _render_quote(s, e, buyer, price, valid_until, unit)
    if problem:
        return ToolResult(ok=False, error=problem)
    leak = guardrails.check_outbound_fields(
        text, list(confidential_values(r)) + list(confidential_values(fresh)), spans)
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
    unit, problem = unit_name(s)
    if problem:
        return ToolResult(ok=False, error=problem)
    qty, problem = _quantity(args.qty_hint)
    if problem:
        return ToolResult(ok=False, error=problem)
    material, problem = _canonical_material(s, args.material)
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
            text = render("request_rates", party_name=p.name, material=material, qty_hint=qty, unit_name=unit)
        else:
            text = render("request_rates_no_qty", party_name=p.name, material=material, unit_name=unit)
        leak = guardrails.check_outbound(text, [])  # G7 word check on the exact text
        if leak:
            return ToolResult(ok=False, error=f"[{leak.guardrail}] {leak.reason}", data=report)
        texts.append((p, text))
    ids = []
    for p, text in texts:
        a = ApprovalRequest(id=s.new_id("appr"), run_id=ctx.run_id, action="request_rates", to_party_id=p.id,
                            args={"material": material, "qty_hint": qty}, preview_text=text,
                            created_at=datetime.now())
        ids.append(s.add_approval(a))
    return ToolResult(ok=True, data={"status": "pending_owner_approval", "approvals": ids, **report},
                      pending_approval_id=ids[0])


def register(reg) -> None:
    reg.register(ToolSpec("notify_owner", "Send a short WhatsApp message to the OWNER only (read-backs, questions, "
        "summaries). Every number in it must have come from a tool result.", NotifyIn, notify_owner,
        side_effect="owner_message", owner="Tarang"))
    reg.register(ToolSpec("draft_quote", "Prepare a quote to the buyer at a price per piece. It is NOT sent: it goes "
        "to the owner for approval. Refused below the walk-away price, with stale rates, with a price in fractions "
        "of a paisa, or when the product has no recipe or the buyer is unknown: then ask the owner.", DraftQuoteIn,
        draft_quote, side_effect="external", needs_approval=True, owner="Tarang"))
    reg.register(ToolSpec("request_rates", "Prepare fixed-template rate requests to up to 5 suppliers/transporters. "
        "NOT sent until the owner approves. material = its name in the rate book (needs an owner-confirmed rate); "
        "qty_hint = just an amount and unit like '2 tonne', or leave it out.", RequestRatesIn, request_rates,
        side_effect="external",
        needs_approval=True, owner="Tarang"))
