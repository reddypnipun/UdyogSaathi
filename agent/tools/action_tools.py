"""Action tools. OWNER: Tarang.

notify_owner: the ONLY message the agent sends without approval, and only to the owner (G4).
draft_quote / request_rates: create an ApprovalRequest with the exact rendered text. They NEVER send.
api/approvals.py sends it after the owner approves (G3).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

from pydantic import BaseModel, Field

from agent import guardrails
from agent.registry import ToolContext, ToolSpec
from agent.templates import render
from shared.models import ApprovalRequest, ToolResult

UNIT_NAME = "Shree Ganesh Fabricators"  # demo unit name; set from settings later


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


def draft_quote(args: DraftQuoteIn, ctx: ToolContext) -> ToolResult:
    s = ctx.store
    e, r = s.get_enquiry(args.enquiry_id), s.get_result(args.enquiry_id)
    if not e or not r:
        return ToolResult(ok=False, error="cost_enquiry must run first")
    block = guardrails.check_quote(r, args.price_per_piece)
    if block:
        return ToolResult(ok=False, error=f"[{block.guardrail}] {block.reason}")
    buyer = s.get_party(e.buyer_id) if e.buyer_id else None
    valid_until = (datetime.now() + timedelta(days=args.valid_days)).date()
    text = render("quote_to_buyer", buyer_name=buyer.name if buyer else "Sir", unit_name=UNIT_NAME,
                  product=e.product, qty=e.qty, price=args.price_per_piece,
                  basis="delivered" if e.freight_payer == "seller" else "ex-works", valid_until=valid_until)
    secrets = [r.walk_away, r.worst_cost, r.expected_cost] + [pp.price for pp in r.price_points if pp.name == "floor"]
    leak = guardrails.check_outbound(text, [x for x in secrets if x != args.price_per_piece])
    if leak:
        return ToolResult(ok=False, error=f"[{leak.guardrail}] {leak.reason}")
    a = ApprovalRequest(id=s.new_id("appr"), run_id=ctx.run_id, action="send_quote", to_party_id=e.buyer_id,
                        args={"enquiry_id": e.id, "price_per_piece": str(args.price_per_piece),
                              "valid_until": str(valid_until)},
                        preview_text=text, created_at=datetime.now())
    s.add_approval(a)
    return ToolResult(ok=True, data={"status": "pending_owner_approval", "preview": text},
                      pending_approval_id=a.id)


def request_rates(args: RequestRatesIn, ctx: ToolContext) -> ToolResult:
    s = ctx.store
    ids = []
    for pid in args.party_ids[:5]:
        p = s.get_party(pid)
        if not p or p.type.value not in ("supplier", "transporter"):
            continue
        text = render("request_rates", party_name=p.name, material=args.material, qty_hint=args.qty_hint,
                      unit_name=UNIT_NAME)
        a = ApprovalRequest(id=s.new_id("appr"), run_id=ctx.run_id, action="request_rates", to_party_id=p.id,
                            args={"material": args.material}, preview_text=text, created_at=datetime.now())
        ids.append(s.add_approval(a))
    if not ids:
        return ToolResult(ok=False, error="no valid supplier/transporter ids")
    return ToolResult(ok=True, data={"status": "pending_owner_approval", "approvals": ids},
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
