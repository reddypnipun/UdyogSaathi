"""Shared contracts for UdyogSaathi (AI Deal Desk).

OWNER: Nipun. Every module imports from here. Do NOT rename or remove a field
without posting in the team chat first (see CLAUDE.md, rule 3).

Rules baked into these models:
- Money and weight are Decimal, never float.
- Anything the AI could not read is Optional and None. Never a guessed default.
- The LLM only ever fills QuoteDraft / EnquiryDraft. Everything with a rupee
  value that is *computed* (Rate, EnquiryResult) comes from engine/ code.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, model_validator


# ---------------------------------------------------------------- enums
class PartyType(str, Enum):
    supplier = "supplier"
    transporter = "transporter"
    buyer = "buyer"
    owner = "owner"


class Channel(str, Enum):
    text = "text"
    voice = "voice"
    photo = "photo"
    dashboard = "dashboard"
    simulate = "simulate"
    # Assisted WhatsApp: a written message the owner copied from their own WhatsApp and imported, naming its sender
    # from the party book (POST /assisted/import). Owner-provided, NOT webhook-verified; the text is still untrusted.
    manual_text = "manual_text"
    # Assisted WhatsApp batch 4: a voice note the owner saved from their own WhatsApp and uploaded, naming its sender
    # (POST /assisted/import-audio), transcribed by the real STT provider. Owner-provided, NOT webhook-verified, and
    # SPOKEN: never a written quotation (read_tools.is_written), so its rates are never firm. Transcript untrusted.
    manual_voice = "manual_voice"


class Unit(str, Enum):
    kg = "kg"
    tonne = "tonne"
    quintal = "quintal"
    piece = "piece"
    trip = "trip"  # transporters


class GstMode(str, Enum):
    included = "included"
    excluded = "excluded"
    unknown = "unknown"


class Basis(str, Enum):
    ex_works = "ex_works"
    delivered = "delivered"


class Light(str, Enum):
    green = "green"
    amber = "amber"
    red = "red"


class QuoteStatus(str, Enum):
    draft = "draft"
    pending_approval = "pending_approval"
    approved = "approved"
    sent = "sent"
    rejected = "rejected"
    expired = "expired"


# ---------------------------------------------------------------- parties and inputs
class Party(BaseModel):
    id: str
    name: str
    type: PartyType
    phone: str  # E.164 without '+', e.g. 919812345678
    city: Optional[str] = None
    distance_km: Optional[Decimal] = None
    is_new: bool = True  # True until it has delivery history
    reliability: Optional[Decimal] = None  # 0-100, None = "new, no data"


class RawInput(BaseModel):
    """Everything that comes in is kept unchanged for audit."""
    id: str
    party_id: Optional[str]
    channel: Channel
    text: Optional[str] = None  # typed text, or the transcript of a voice note
    media_id: Optional[str] = None
    media_url: Optional[str] = None
    received_at: datetime


# ---------------------------------------------------------------- what the LLM extracts
class QuoteDraft(BaseModel):
    """Output of agent/tools/read_tools.extract_quote. The ONLY shape the LLM fills for rates.

    Unknown -> None and listed in missing_fields. Never guessed.
    """
    party_kind: Literal["supplier", "transporter"]
    material: Optional[str] = None  # e.g. "MS angle", "HR sheet"
    grade: Optional[str] = None
    size: Optional[str] = None
    rate: Optional[Decimal] = None  # number as spoken/written
    unit: Optional[Unit] = None
    gst_mode: GstMode = GstMode.unknown
    gst_pct: Optional[Decimal] = None
    basis: Optional[Basis] = None
    # transporter fields
    route_from: Optional[str] = None
    route_to: Optional[str] = None
    truck_capacity_kg: Optional[Decimal] = None
    loading_charge: Optional[Decimal] = None
    unloading_charge: Optional[Decimal] = None
    waiting_charge: Optional[Decimal] = None
    # terms
    payment_terms_days: Optional[int] = None
    valid_until: Optional[date] = None
    is_written: bool = False  # False for voice notes/calls
    raw_input_id: Optional[str] = None
    missing_fields: list[str] = Field(default_factory=list)
    confidence_notes: Optional[str] = None  # e.g. "rate heard as 84 or 94"


class EnquiryDraft(BaseModel):
    """Output of extract_enquiry: buyer asks for a price."""
    product: Optional[str] = None
    qty: Optional[int] = None
    spec: Optional[str] = None
    deadline: Optional[date] = None
    place: Optional[str] = None
    freight_payer: Optional[Literal["seller", "buyer"]] = None
    buyer_price: Optional[Decimal] = None  # per piece, if the buyer named one
    missing_fields: list[str] = Field(default_factory=list)


class Missing(BaseModel):
    """Returned by the engine instead of guessing. The agent must ask the owner."""
    missing: list[str]
    reason: str = "required to compute without guessing"


# ---------------------------------------------------------------- rate book (engine output)
class Rate(BaseModel):
    id: Optional[str] = None
    party_id: str
    material: str
    rate_per_kg_ex_gst: Decimal
    gst_pct: Optional[Decimal] = None
    gst_claimable: bool = True
    basis: Basis
    freight_per_kg: Optional[Decimal] = None  # filled by landed-cost step for ex_works
    loading_per_kg: Decimal = Decimal("0")
    terms_days: Optional[int] = None
    quoted_on: date
    valid_until: date
    validity_assumed: bool = False
    is_firm: bool = False  # written AND explicitly firm
    is_volatile: bool = True  # steel = volatile
    confirmed_by_owner: bool = False  # set only after the owner confirms the read-back
    rejected_by_owner: bool = False  # the owner said the read-back is wrong: kept for the record, never costed
    raw_input_id: Optional[str] = None

    @model_validator(mode="after")
    def _one_decision(self) -> "Rate":
        return _check_decision(self)


def _check_decision(rate):
    """Owner decision states: awaiting (neither flag), confirmed, rejected. Never both."""
    if rate.confirmed_by_owner and rate.rejected_by_owner:
        raise ValueError("a rate cannot be both confirmed and rejected by the owner")
    return rate


class FreightRate(BaseModel):
    id: Optional[str] = None
    party_id: str
    route_from: str
    route_to: str
    trip_rate: Decimal
    loading: Decimal = Decimal("0")
    unloading: Decimal = Decimal("0")
    waiting: Decimal = Decimal("0")
    capacity_kg: Decimal
    is_verbal: bool = True
    quoted_on: date
    valid_until: date
    confirmed_by_owner: bool = False
    rejected_by_owner: bool = False  # same states and rule as Rate
    raw_input_id: Optional[str] = None

    @model_validator(mode="after")
    def _one_decision(self) -> "FreightRate":
        return _check_decision(self)


class Recipe(BaseModel):
    product: str
    material: str
    kg_per_piece: Decimal  # wastage included
    conversion_cost_per_piece: Decimal  # machine + labour + packing + overheads
    confidence: Literal["high", "low"] = "high"  # low = draft recipe, extra wastage


class Settings(BaseModel):
    # Trusted workspace directory value; absent for older workspaces and local stores.
    workshop_city: Optional[str] = None
    floor_pct: Decimal = Decimal("0.15")
    cushion_pct: Decimal = Decimal("0.02")
    target_pct: Decimal = Decimal("0.20")
    stretch_pct: Decimal = Decimal("0.25")
    buffer_volatile: Decimal = Decimal("0.03")
    buffer_verbal_freight: Decimal = Decimal("0.05")
    draft_wastage: Decimal = Decimal("0.05")
    cost_of_money: Decimal = Decimal("0.18")  # per year; terms cost is 0 in the hackathon
    # T3.5: a month-on-month change of the average rate at or above this fraction is a price_move alert
    # (0.05 = 5%). A prototype policy, not an industry standard. Not used in costing.
    price_move_threshold_pct: Decimal = Decimal("0.05")
    owner_phone: str = ""

    @model_validator(mode="after")
    def _check_ranges(self) -> "Settings":
        """N3.4: PUT /settings returns 422 with this message when a value is out of range."""
        def within(name: str, hi: str) -> None:
            v = getattr(self, name)
            if not Decimal("0") <= v <= Decimal(hi):
                raise ValueError(f"{name} must be between 0 and {Decimal(hi) * 100:.0f}% (0 to {hi}), got {v}")
        if self.workshop_city is not None:
            city = self.workshop_city.strip()
            if not city or len(city) > 80 or any(ord(c) < 32 for c in city):
                raise ValueError("workshop_city must be a city name of at most 80 characters")
            self.workshop_city = city
        within("floor_pct", "0.60")
        within("cushion_pct", "0.10")
        for b in ("buffer_volatile", "buffer_verbal_freight", "draft_wastage"):
            within(b, "0.20")
        if self.target_pct <= self.floor_pct:
            raise ValueError(f"target_pct ({self.target_pct}) must be above floor_pct ({self.floor_pct})")
        if self.stretch_pct <= self.target_pct:
            raise ValueError(f"stretch_pct ({self.stretch_pct}) must be above target_pct ({self.target_pct})")
        if self.stretch_pct >= Decimal("1"):
            raise ValueError(f"stretch_pct must be below 1, got {self.stretch_pct}")
        if not self.price_move_threshold_pct.is_finite() or \
                not (Decimal("0") < self.price_move_threshold_pct <= Decimal("1")):
            raise ValueError(f"price_move_threshold_pct must be above 0 and at most 100% (a fraction, 0.05 = 5%), "
                             f"got {self.price_move_threshold_pct}")
        return self


# ---------------------------------------------------------------- enquiries and pricing
class Enquiry(BaseModel):
    id: str
    buyer_id: Optional[str]
    product: str
    qty: int
    spec: Optional[str] = None
    deadline: Optional[date] = None
    place: Optional[str] = None
    freight_payer: Literal["seller", "buyer"] = "buyer"
    outbound_freight_per_piece: Optional[Decimal] = None
    buyer_price: Optional[Decimal] = None
    created_at: datetime


class CostLine(BaseModel):
    label: str  # "steel (Sharma, ₹84.20/kg delivered)", "freight", "conversion" ...
    per_piece: Decimal
    buffer_pct: Decimal = Decimal("0")


class PricePoint(BaseModel):
    name: Literal["floor", "suggested", "stretch", "buyer"]
    price: Decimal
    profit_per_piece: Decimal  # vs worst case W
    margin_pct: Decimal
    light: Light


class EnquiryResult(BaseModel):
    enquiry_id: str
    expected_cost: Decimal  # C
    worst_cost: Decimal  # W
    breakdown: list[CostLine]
    best_supplier_id: Optional[str] = None
    best_transporter_id: Optional[str] = None
    price_points: list[PricePoint]
    walk_away: Decimal  # == floor price. NEVER leaves the system (guardrail G7)
    light_at_buyer_price: Optional[Light] = None
    reasons: list[str] = Field(default_factory=list)  # why red/amber
    options: list[str] = Field(default_factory=list)  # what would fix red
    stale_rate_ids: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class Quote(BaseModel):
    id: str
    enquiry_id: str
    buyer_id: Optional[str]
    price_per_piece: Decimal
    qty: int
    basis: Basis
    valid_until: date
    status: QuoteStatus = QuoteStatus.draft
    approval_id: Optional[str] = None


class Delivery(BaseModel):
    id: str
    party_id: str
    promised_on: date
    delivered_on: Optional[date]
    qty_ordered_kg: Decimal
    qty_received_kg: Optional[Decimal]
    quoted_amount: Decimal
    billed_amount: Optional[Decimal]


class Alert(BaseModel):
    id: str
    kind: Literal["price_move", "stale_rate", "guardrail", "info"]
    message: str
    created_at: datetime
    seen: bool = False


# ---------------------------------------------------------------- AGENT contracts
class EventKind(str, Enum):
    inbound_message = "inbound_message"  # supplier/transporter/buyer wrote on WhatsApp
    owner_message = "owner_message"  # the owner wrote to the agent
    enquiry_created = "enquiry_created"  # owner typed an enquiry on the dashboard
    approval_decided = "approval_decided"  # owner approved/rejected a pending action
    schedule_tick = "schedule_tick"  # cron: stale rates, weekly asks


class AgentEvent(BaseModel):
    id: str
    kind: EventKind
    party_id: Optional[str] = None
    raw_input_id: Optional[str] = None
    enquiry_id: Optional[str] = None
    approval_id: Optional[str] = None
    text: Optional[str] = None  # message text or transcript (untrusted!)
    created_at: datetime


class StepType(str, Enum):
    llm = "llm"
    tool_call = "tool_call"
    tool_result = "tool_result"
    guardrail_block = "guardrail_block"
    approval_requested = "approval_requested"
    final = "final"
    error = "error"


class AgentStep(BaseModel):
    run_id: str
    idx: int
    type: StepType
    name: Optional[str] = None  # tool name or guardrail id
    summary: str  # one human-readable line for the trace viewer
    payload: dict[str, Any] = Field(default_factory=dict)
    at: datetime


class AgentRun(BaseModel):
    id: str
    event_id: str
    status: Literal["running", "done", "waiting_approval", "blocked", "error", "budget_exceeded"]
    steps: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    started_at: datetime
    ended_at: Optional[datetime] = None
    final_text: Optional[str] = None


class ApprovalStatus(str, Enum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    expired = "expired"


class DeliveryStatus(str, Enum):
    """What happened to an approval's external message (T3.4). Only `accepted` means WhatsApp took it, and even that
    is not proof that the recipient got it. `sending` = the one send was claimed and its outcome never recorded
    (e.g. a crash): it may have been sent. `refused` = an approve was turned into a rejection by a check, or (manual
    mode) an approved message failed its safety re-check when its WhatsApp link was asked for: no further link.
    Manual outbound mode (Assisted WhatsApp, batch 2): the app never sends; the owner opens WhatsApp (Click-to-Chat)
    and presses Send. `awaiting_manual_send` = approved, nothing sent by the app. `owner_confirmed_sent` = the OWNER
    said they sent it: their statement, not verified delivery."""
    not_attempted = "not_attempted"  # approved, but no recipient to send to: nothing sent
    sending = "sending"
    dry_run = "dry_run"  # simulated: nothing left the machine
    accepted = "accepted"
    failed = "failed"  # known not accepted
    unknown = "unknown"  # may or may not have been delivered
    refused = "refused"  # a check refused it: nothing (more) sent by the app
    awaiting_manual_send = "awaiting_manual_send"  # manual mode: approved; the owner sends it on WhatsApp themselves
    owner_confirmed_sent = "owner_confirmed_sent"  # manual mode: the owner says they sent it (not verified)


class ApprovalRequest(BaseModel):
    """Created by the agent for EVERY external side effect. Executed only by api/approvals.py
    after a human decides. The LLM never executes the action itself."""
    id: str
    run_id: str
    action: Literal["send_quote", "send_message", "request_rates", "award_order"]
    args: dict[str, Any]
    preview_text: str  # exactly what will be sent, already rendered from a template
    to_party_id: Optional[str] = None
    status: ApprovalStatus = ApprovalStatus.pending
    created_at: datetime
    decided_at: Optional[datetime] = None
    decided_by: Optional[str] = None
    owner_note: Optional[str] = None
    # T3.4 delivery record, READ-ONLY: filled by the store from its delivery record (AgentStore.record_delivery);
    # add_approval ignores whatever is passed here. None = no record (pending, an owner rejection, or an approval
    # from before T3.4 / interrupted before its send was claimed: then it is NOT known whether anything was sent).
    delivery_status: Optional[DeliveryStatus] = None
    delivery_message_id: Optional[str] = None  # WhatsApp's message id once Meta accepted it (not proof of delivery)
    delivery_error: Optional[str] = None  # short, sanitised reason (no body, phone, token or URL)
    delivery_updated_at: Optional[datetime] = None


class MemoryNote(BaseModel):
    """Long-term, owner-visible memory about a party. Owner can delete any note."""
    id: str
    party_id: str
    text: str  # e.g. "Quotes GST extra unless asked"
    source_run_id: Optional[str] = None
    created_at: datetime


class ToolResult(BaseModel):
    """What every tool handler returns. Serialised to JSON for the LLM."""
    ok: bool
    data: Any = None
    error: Optional[str] = None
    pending_approval_id: Optional[str] = None
    ask_owner: Optional[str] = None  # set when the tool needs the owner to answer something
