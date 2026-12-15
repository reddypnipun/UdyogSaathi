"""Rate-book and memory tools. OWNER: Tarang (storage) with Nipun (normalise).

stage_rate never makes a rate usable: it is saved with confirmed_by_owner=False and the owner
confirms the read-back on WhatsApp (button) or the dashboard (guardrail G12).
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, Field

from agent.registry import ToolContext, ToolSpec
from shared.models import Enquiry, FreightRate, MemoryNote, Missing, QuoteDraft, ToolResult


class StageRateIn(BaseModel):
    draft: QuoteDraft = Field(description="the QuoteDraft returned by extract_quote, unchanged")
    party_id: Optional[str] = Field(default=None, description="the supplier/transporter in the party book when the "
        "message has no sender (an owner instruction quoting a rate): pass the id found via get_party_profile. "
        "Leave null for imports, where the sender is the event's party. Never invent an id.")


class LookupIn(BaseModel):
    material: str


class PartyIn(BaseModel):
    party_id: str


class NoteIn(BaseModel):
    party_id: str
    text: str = Field(description="one durable fact, under 120 characters, no phone numbers")


class CreateEnquiryIn(BaseModel):
    product: str
    qty: int
    place: str
    freight_payer: str = Field(description="'seller' or 'buyer'")
    buyer_price: Optional[Decimal] = None
    spec: Optional[str] = None
    deadline: Optional[date] = Field(default=None, description="the date the buyer needs it by (YYYY-MM-DD), as "
                                     "extract_enquiry read it; null if the buyer gave none. Never guess one")


def stage_rate(args: StageRateIn, ctx: ToolContext) -> ToolResult:
    from engine import normalise
    party = ctx.store.get_party(ctx.event.party_id) if ctx.event.party_id else None
    if party is None and args.party_id:
        candidate = ctx.store.get_party(args.party_id)
        if candidate is not None and candidate.type.value in ("supplier", "transporter"):
            party = candidate
    if party is None:
        # No sender on this message (owner instruction) and no party named: never guess whose rate this is.
        return ToolResult(ok=False, error="missing: party (this message has no sender; pass party_id of the "
                                           "supplier/transporter in the party book)",
                          ask_owner="Whose rate is this? Name the supplier/transporter as recorded in contacts.")
    out = normalise(args.draft, ctx.event.created_at.date(), party)
    if isinstance(out, Missing):
        return ToolResult(ok=False, error="missing: " + ", ".join(out.missing),
                          ask_owner="Need " + ", ".join(out.missing))
    out.party_id = party.id
    out.confirmed_by_owner = False
    rid = ctx.store.add_rate(out)
    kind = "freight" if isinstance(out, FreightRate) else "material"
    return ToolResult(ok=True, data={"rate_id": rid, "kind": kind, "status": "awaiting_owner_confirmation",
                                     "normalised": out.model_dump(mode="json")})


def lookup_rates(args: LookupIn, ctx: ToolContext) -> ToolResult:
    today = ctx.event.created_at.date()
    rows = [{"rate_id": r.id, "party_id": r.party_id, "rate_per_kg_ex_gst": str(r.rate_per_kg_ex_gst),
             "basis": r.basis.value, "valid_until": str(r.valid_until), "stale": r.valid_until < today}
            for r in ctx.store.rates_for(args.material)]
    return ToolResult(ok=True, data=rows)


def get_party_profile(args: PartyIn, ctx: ToolContext) -> ToolResult:
    p = ctx.store.get_party(args.party_id)
    if not p:
        return ToolResult(ok=False, error="unknown party")
    return ToolResult(ok=True, data={**p.model_dump(mode="json", exclude={"phone"}),
                                     "notes": [n.text for n in ctx.store.notes_for(p.id)]})


def remember_note(args: NoteIn, ctx: ToolContext) -> ToolResult:
    import re
    if len(args.text) > 160 or re.search(r"\d{7,}", args.text.replace(" ", "")):
        return ToolResult(ok=False, error="note too long or contains a phone-like number")
    ctx.store.add_note(MemoryNote(id=ctx.store.new_id("note"), party_id=args.party_id, text=args.text,
                                  source_run_id=ctx.run_id, created_at=datetime.now()))
    return ToolResult(ok=True, data={"saved": True})


def create_enquiry(args: CreateEnquiryIn, ctx: ToolContext) -> ToolResult:
    e = Enquiry(id=ctx.store.new_id("enq"), buyer_id=ctx.event.party_id, product=args.product, qty=args.qty,
                place=args.place, freight_payer=args.freight_payer, buyer_price=args.buyer_price, spec=args.spec,
                deadline=args.deadline, created_at=datetime.now())
    ctx.store.add_enquiry(e)
    return ToolResult(ok=True, data={"enquiry_id": e.id})


def register(reg) -> None:
    reg.register(ToolSpec("stage_rate", "Normalise a QuoteDraft to Rs/kg ex-GST (or freight per trip) and save it as "
        "UNCONFIRMED in the rate book. Returns rate_id and the normalised values for your read-back to the owner, or "
        "the list of missing fields.", StageRateIn, stage_rate, side_effect="internal", owner="Tarang"))
    reg.register(ToolSpec("lookup_rates", "List owner-confirmed rates for a material with validity and a stale flag.",
        LookupIn, lookup_rates, owner="Tarang"))
    reg.register(ToolSpec("get_party_profile", "Get a party's name, type, city, reliability (null = new, no data) "
        "and remembered notes.", PartyIn, get_party_profile, owner="Tarang"))
    reg.register(ToolSpec("remember_note", "Save one durable, owner-visible fact about a party for next time.",
        NoteIn, remember_note, side_effect="internal", owner="Tarang"))
    reg.register(ToolSpec("create_enquiry", "Create an enquiry from a buyer message once product, qty and place are "
        "known. Returns enquiry_id.", CreateEnquiryIn, create_enquiry, side_effect="internal", owner="Tarang"))
