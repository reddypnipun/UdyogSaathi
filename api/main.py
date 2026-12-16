"""FastAPI app: WhatsApp webhook, dashboard REST API, approvals. OWNER: Tarang.

Run locally:  uvicorn api.main:app --reload --port 8000
Every route below is a contract Priyanshu's dashboard builds against (docs/CONTRACTS.md).
No route serves mock data: what is not stored yet is a 404/409, never a stand-in.
"""
from __future__ import annotations

import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal

from dotenv import load_dotenv
from fastapi import Body, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from sqlalchemy import text

load_dotenv()

from api import (approvals, assisted, auth_routes, contact_routes, hosted_agent_routes, hosted_provider_routes, hosted_rate_routes,  # noqa: E402
                 hosted_approval_routes, manual, whatsapp, workspace_context)
from api.deps import AgentUnavailable, close_store, get_store, process_event, require_agent  # noqa: E402
from shared.models import AgentEvent, EventKind, Settings  # noqa: E402


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Open (and seed) the store before the first request; a failure raises, so the server never starts serving or
    answers /health. Close it on shutdown (SqlStore releases its connections).
    STORAGE_MODE (api.workspace_context): unset/local = exactly the above. Malformed = refuse to start. hosted =
    refuse to start until hosted activation is accepted (5.12). Nothing is opened before the mode is known, so a refused start leaves
    nothing behind."""
    if workspace_context.execution_mode() is workspace_context.ExecutionMode.HOSTED:
        workspace_context.refuse_hosted_startup()
    get_store()
    try:
        yield
    finally:
        close_store()


app = FastAPI(title="UdyogSaathi API", lifespan=lifespan)

# Manual outbound mode (or a misconfigured mode) answers browsers only from the local dashboard: its WhatsApp links
# hold real numbers and quotes. Not authentication: the API has no login and must stay on 127.0.0.1.
LOCAL_DASHBOARD_ORIGINS = ("http://127.0.0.1:3000", "http://localhost:3000")


log = logging.getLogger(__name__)
# The Host a local client uses: 127.0.0.1 or localhost, any port (the launcher's --port).
_HOST_RE = re.compile(r"(127\.0\.0\.1|localhost)(:[0-9]{1,5})?")


def local_request_refusal(headers) -> str | None:
    """Manual (or invalid) outbound mode: why this request must not reach the app, or None. Defence in depth for a
    server bound to 127.0.0.1, NOT authentication (anything that can reach the port without a browser passes):
    - Host must be 127.0.0.1 or localhost (any port): a page on another site name that re-points to 127.0.0.1 (DNS
      rebinding) is refused;
    - Origin absent (a local CLI such as curl) or exactly a local dashboard origin; any other Origin, including
      "null" (sandboxed pages, file://), is refused. Browsers send Origin on every cross-site POST, so a page on
      another site can no longer approve, link or mark anything sent, even though it could never read the answer.
    Reasons never repeat the header values."""
    hosts = [v for k, v in headers if k == b"host"]
    origins = [v for k, v in headers if k == b"origin"]
    if len(hosts) != 1 or not _HOST_RE.fullmatch(hosts[0].decode("latin-1").lower()):
        return "This server only answers requests addressed to 127.0.0.1 or localhost in manual WhatsApp mode."
    if origins and (len(origins) > 1 or origins[0].decode("latin-1") not in LOCAL_DASHBOARD_ORIGINS):
        return "This server only answers the local dashboard (or a local tool) in manual WhatsApp mode."
    return None


class ModeCORS:
    """By execution mode, then outbound mode, decided per request.
    Hosted (Batch 5.4): NO CORS at all: the dashboard and the API share one origin behind the reverse proxy, so no
    cross-origin read is ever granted (no wildcard, no credentialed CORS) and a cross-origin preflight reaches the
    workspace middleware, which refuses it (OPTIONS is in no route policy). The local manual-mode boundary below does
    not apply (it is for a server on 127.0.0.1); the outbound mode itself is NOT changed, and every delivery path stays
    refused in hosted mode (refuse_in_hosted) until its later milestone.
    Local, cloud outbound: CORS for any origin, nothing else (unchanged). Local otherwise: the local request boundary
    first (403 before any route runs, so nothing is changed), then CORS for the local dashboard (preflights included)."""

    def __init__(self, app):
        self.app = app
        self.open = CORSMiddleware(app, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
        self.local = CORSMiddleware(app, allow_origins=list(LOCAL_DASHBOARD_ORIGINS), allow_methods=["*"],
                                    allow_headers=["*"])

    async def __call__(self, scope, receive, send):
        try:
            hosted = workspace_context.execution_mode() is workspace_context.ExecutionMode.HOSTED
        except workspace_context.InvalidExecutionMode:
            hosted = False  # the workspace middleware answers 500 for a misconfigured mode
        if hosted:
            return await self.app(scope, receive, send)
        if whatsapp.outbound_mode() == "cloud":
            return await self.open(scope, receive, send)
        if scope["type"] in ("http", "websocket"):
            why = local_request_refusal(scope.get("headers") or [])
            if why:
                log.warning("refused a request to %s: not from the local dashboard or a local tool", scope.get("path"))
                if scope["type"] == "websocket":
                    return await send({"type": "websocket.close", "code": 1008})
                return await JSONResponse({"detail": why}, status_code=403)(scope, receive, send)
        await self.local(scope, receive, send)


# Inner: the workspace boundary (local: pass-through; hosted: 503 unless active, route allowlist, per-request store).
# Outer (added last): the existing CORS / local request boundary, unchanged, so refusals keep their CORS headers.
app.add_middleware(workspace_context.WorkspaceContextMiddleware)
app.add_middleware(ModeCORS)
workspace_context.register_error_handlers(app)
app.include_router(whatsapp.router)
app.include_router(approvals.router)
app.include_router(assisted.router)  # POST /assisted/import (ASSISTED_ENABLED=1 and dry run only)
app.include_router(manual.router)  # Click-to-Chat link and owner-confirmed sending (WHATSAPP_OUTBOUND_MODE=manual)
app.include_router(auth_routes.router)  # /auth/login, /auth/logout, /auth/session, /auth/workspace: hosted only (404
# locally); admitted in hosted mode only through workspace_context.ROUTE_POLICY
app.include_router(contact_routes.router)  # owner-only hosted workspace contact management
app.include_router(hosted_approval_routes.router)  # 5.7 hosted owner approvals + manual delivery; never sends
app.include_router(hosted_agent_routes.router)  # 5.8 durable hosted agent jobs (hosted only; 404 locally)
app.include_router(hosted_provider_routes.router)  # bounded hosted voice and market provider reads
app.include_router(hosted_rate_routes.router)  # owner-authorized hosted supplier rate decisions


@app.exception_handler(AgentUnavailable)
async def agent_unavailable(_request: Request, exc: AgentUnavailable):
    """503 with our own message (no key, provider text or traceback). Handled inside the CORS middleware, so the
    dashboard can read it instead of seeing a network failure. Only this exception type: other errors stay 500."""
    return JSONResponse({"detail": str(exc)}, status_code=503)


@app.get("/health")
def health():
    if workspace_context.execution_mode() is workspace_context.ExecutionMode.HOSTED:
        runtime = workspace_context.active_runtime(app)
        if runtime is None or runtime.closed or (runtime.execution is not None and runtime.execution.alive() == 0):
            raise HTTPException(503, "hosted runtime unavailable")
        # A runtime without a database owner (in-memory stores) has no engine to probe. One WITH an owner must answer
        # on both the control and the workspace engine; anything missing or failing is unavailable (fail closed).
        owner = runtime._owner
        try:
            if owner is not None:
                with owner.control.connect() as control, owner.runtime.connect() as workspace:
                    control.execute(text("SELECT 1"))
                    workspace.execute(text("SELECT 1"))
        except Exception:
            raise HTTPException(503, "hosted runtime unavailable") from None
    return {"ok": True, "time": datetime.now(timezone.utc).isoformat()}


# ---------------- rate book
def _today() -> date:
    """Server date for the stale flag (tests pin it)."""
    return date.today()


def _rate_row(rate, store, today: date) -> dict:
    """A stored Rate plus the Rate book fields of web/mock/rates.json (T2.4). Nothing is guessed:
    landed_per_kg is the EFFECTIVE costing rate (engine.landed.landed_per_kg: GST included only when the
    owner said it is not claimable), rounded with r2, or null when the engine says it is Missing
    (e.g. ex-works with no freight on the rate: freight depends on the order). gst_per_kg and
    gross_landed_per_kg show the GST that sits behind that figure: gross always includes GST (when the
    percentage is known), so RS 85/kg + 18% GST extra shows base 85.00, GST 15.30, gross 100.30 even
    while the effective costing rate excludes a claimable GST. freight_per_kg_applied is the freight the
    engine actually used (0 for delivered: inbound freight is never added twice). reliability is the
    party's stored value, null = new / no data. stale = valid_until before today."""
    from engine.landed import gst_per_kg, gross_landed_per_kg, landed_per_kg
    from engine.money import r2
    from shared.models import Missing
    party = store.get_party(rate.party_id)
    landed = landed_per_kg(rate, None)
    gross = gross_landed_per_kg(rate, None)
    gst = gst_per_kg(rate)
    freight_applied = None
    if not isinstance(landed, Missing):
        freight_applied = str(r2({c.label: c.per_piece for c in landed[1]}.get("freight")))
    return rate.model_dump(mode="json") | {
        "party_name": party.name if party else None,
        "landed_per_kg": None if isinstance(landed, Missing) else str(r2(landed[0])),
        "gst_per_kg": None if gst is None else str(r2(gst)),
        "gross_landed_per_kg": None if isinstance(gross, Missing) else str(r2(gross[0])),
        "freight_per_kg_applied": freight_applied,
        "reliability": party.model_dump(mode="json")["reliability"] if party else None,
        "stale": rate.valid_until < today,
    }


@app.get("/rates")
def list_rates(material: str | None = None, include_unconfirmed: bool = True, include_rejected: bool = False):
    """Material rates. No material (or a blank one) means EVERY stored material: an empty search must
    never silently default to one material. An explicit material filters case-insensitively (store)."""
    s, today = get_store(), _today()
    names = s.materials() if material is None or not material.strip() else [material.strip()]
    return [_rate_row(r, s, today) for name in names
            for r in s.rates_for(name, include_unconfirmed, include_rejected)]


def _freight_row(freight, store, today: date) -> dict:
    """A stored FreightRate plus display fields. total_trip_cost is engine.freight.all_in_trip (trip +
    loading + unloading + waiting). per_kg_at_capacity is that total divided by the truck CAPACITY and is
    labelled as such by the UI: it is NOT the cost of any actual shipment, whose load may be smaller."""
    from engine.freight import all_in_trip
    from engine.money import r2
    party = store.get_party(freight.party_id)
    total = all_in_trip(freight)
    return freight.model_dump(mode="json") | {
        "party_name": party.name if party else None,
        "reliability": party.model_dump(mode="json")["reliability"] if party else None,
        "stale": freight.valid_until < today,
        "additional_charges": str(r2(freight.loading + freight.unloading + freight.waiting)),
        "total_trip_cost": str(r2(total)),
        "per_kg_at_capacity": str(r2(total / freight.capacity_kg)) if freight.capacity_kg else None,
    }


@app.get("/freight-rates")
def list_freight_rates(include_unconfirmed: bool = True, include_rejected: bool = False):
    """Transporter quotations (the freight half of the rate book), so the Rates & comparison screen can
    list, compare and let the owner confirm/reject them through the same authorized endpoints as
    material rates (POST /rates/{id}/confirm|reject locally, /hosted/rates/{id}/... when hosted)."""
    s, today = get_store(), _today()
    return [_freight_row(f, s, today)
            for f in s.freight_rates(include_unconfirmed, include_rejected)]


class GstTreatmentIn(BaseModel):
    """The owner's explicit GST-recoverability choice for one material rate (guarded correction)."""
    gst_claimable: bool


@app.post("/rates/{rate_id}/gst-treatment")
def set_rate_gst_treatment(rate_id: str, body: GstTreatmentIn):
    """Owner correction of one rate's GST treatment. Historical stored values are NEVER changed silently:
    this endpoint is the explicit act, it returns the previous treatment, and only a MATERIAL rate can be
    corrected (404 unknown/material-mismatch, 409 for a rejected rate). Costing picks the new treatment up
    on the next recost; already-saved enquiry results are not rewritten by this call."""
    s = get_store()
    existing = s.get_rate(rate_id)
    if existing is None or not hasattr(existing, "rate_per_kg_ex_gst"):
        raise HTTPException(404, "material rate not found")
    if existing.rejected_by_owner:
        raise HTTPException(409, "a rejected rate's GST treatment cannot be changed")
    previous = s.set_gst_claimable(rate_id, body.gst_claimable)
    if previous is None:
        raise HTTPException(404, "material rate not found")
    return {"ok": True, "rate_id": rate_id, "gst_claimable": body.gst_claimable,
            "previous_gst_claimable": previous}


def _rate_decision(rate_id: str, confirm: bool) -> dict:
    """200 when decided now or already decided the same way; 409 for the opposite decision; 404 unknown id."""
    outcome = whatsapp.decide_rate(rate_id, confirm)
    if outcome == "not_found":
        raise HTTPException(404)
    if outcome == "conflict":
        raise HTTPException(409, "already rejected" if confirm else "already confirmed")
    return {"ok": True}


@app.post("/rates/{rate_id}/confirm")
def confirm_rate(rate_id: str):
    """Owner confirms the read-back (G12). The WhatsApp 'Confirm' button does the same."""
    return _rate_decision(rate_id, True)


@app.post("/rates/{rate_id}/reject")
def reject_rate(rate_id: str):
    """Owner says the read-back is wrong: the rate is kept but never used. The WhatsApp 'Wrong' button does the same.
    A new rejection asks the agent to find out what was wrong."""
    return _rate_decision(rate_id, False)


@app.get("/parties")
def parties():
    return [p.model_dump(mode="json", exclude={"phone"}) for p in get_store().list_parties()]


# ---------------- enquiries
class EnquiryIn(BaseModel):
    """What the owner typed. Nothing is defaulted for them (unknown stays unknown): product, quantity, place and who
    pays freight are required; buyer and buyer price may be left out (null). When we pay freight ("seller") the
    owner may give our outbound freight per piece (Rs, >= 0); left out, the engine asks for it (Missing). It is
    refused when the buyer pays freight, so a stray number is never added to the cost."""
    buyer_id: str | None = None
    product: str = Field(min_length=1, max_length=120)
    qty: int = Field(gt=0)
    place: str = Field(min_length=1, max_length=120)
    freight_payer: Literal["seller", "buyer"]
    outbound_freight_per_piece: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    buyer_price: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _outbound_only_when_we_pay(self):
        if self.freight_payer == "buyer" and self.outbound_freight_per_piece is not None:
            raise ValueError("outbound_freight_per_piece is only for enquiries where we pay freight (freight_payer "
                             "'seller'); leave it out when the buyer pays")
        return self

    @field_validator("product", "place")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be blank")
        return v


@app.post("/enquiries")
def create_enquiry(body: EnquiryIn):
    """Stores the enquiry once, then hands it to the agent (enquiry_created: the agent costs it with the engine; it
    cannot create another enquiry, create_enquiry is not allowed for this event). run_id = that agent run."""
    from shared.models import Enquiry, PartyType
    s = get_store()
    if body.buyer_id is not None:
        buyer = s.get_party(body.buyer_id)
        if not buyer or buyer.type != PartyType.buyer:
            raise HTTPException(422, f"buyer_id {body.buyer_id!r} is not a buyer in the party book")
    require_agent()  # 503 before the enquiry is stored: a retry later never leaves an unhandled duplicate behind
    e = Enquiry(id=s.new_id("enq"), created_at=datetime.now(), **body.model_dump())
    s.add_enquiry(e)
    run = process_event(AgentEvent(id=s.new_id("ev"), kind=EventKind.enquiry_created, enquiry_id=e.id,
                                   created_at=e.created_at))
    return {"enquiry_id": e.id, "run_id": run.id if run else None}


@app.get("/enquiries")
def list_enquiries():
    """Stored enquiries, newest first ([] when none)."""
    return [e.model_dump(mode="json") for e in get_store().list_enquiries()]


def _costed_result(store, enquiry_id: str):
    """The stored result of this enquiry. 404 = no such enquiry; 409 = it exists but is not costed (yet, or the
    engine could not cost it: the agent asks the owner for what is missing). Never a stand-in result."""
    if store.get_enquiry(enquiry_id) is None:
        raise HTTPException(404, f"unknown enquiry {enquiry_id}")
    r = store.get_result(enquiry_id)
    if r is None or r.enquiry_id != enquiry_id:
        raise HTTPException(409, "not costed yet: the agent is still working on it or is waiting for the owner")
    # Display and slider checks always use today's deterministic costing. A changed rate, GST treatment,
    # recipe, route or setting must never leave yesterday's profitability light on screen.
    current = recost_enquiries(store, [enquiry_id], _today())
    if enquiry_id not in current["results"]:
        raise HTTPException(409, "costing needs recalculation: " +
                            current["failed"].get(enquiry_id, "current inputs are incomplete"))
    fresh = current["results"][enquiry_id]
    if fresh.stale_rate_ids:
        raise HTTPException(409, "costing needs fresh supplier rates before profitability can be shown")
    return fresh


@app.get("/enquiries/{enquiry_id}/result")
def enquiry_result(enquiry_id: str):
    r = _costed_result(get_store(), enquiry_id)
    if workspace_context.is_hosted() and workspace_context.require_scope().principal.role != workspace_context.OWNER:
        return r.model_dump(mode="json", exclude={"walk_away"}) | {
            "price_points": [p.model_dump(mode="json") for p in r.price_points if p.name != "floor"]}
    return r.model_dump(mode="json", exclude={"walk_away"}) | {"walk_away": str(r.walk_away)}


class RecostIn(BaseModel):
    """Owner-supplied missing details for recalculating ONE existing enquiry (never a new one). Every field
    is optional; only the ones sent change. outbound_freight_per_piece is the seller-paid freight per piece
    (Rs) the engine needs when freight_payer is "seller"."""
    outbound_freight_per_piece: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    freight_payer: Literal["seller", "buyer"] | None = None
    buyer_price: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    place: str | None = Field(default=None, min_length=1, max_length=120)
    product: str | None = Field(default=None, min_length=1, max_length=120)
    qty: int | None = Field(default=None, gt=0)


def _dry_cost(store, enquiry_id: str):
    """Cost one enquiry WITHOUT saving (the _Prospective view recost_enquiries uses for settings changes)."""
    from agent.registry import ToolContext
    from agent.tools.math_tools import CostIn, cost_enquiry_tool
    view = _Prospective(store, store.settings())
    ev = AgentEvent(id="costing_diagnosis", kind=EventKind.enquiry_created,
                    created_at=datetime.now())
    ctx = ToolContext(run_id="costing_diagnosis", event=ev, store=view, llm=None,
                      settings=view.settings(), seen_numbers=set())
    return cost_enquiry_tool(CostIn(enquiry_id=enquiry_id), ctx), view


def _missing_from_error(error: str | None) -> list[str]:
    if error and error.startswith("missing:"):
        return [m.strip() for m in error[len("missing:"):].split(",") if m.strip()]
    return []


@app.get("/enquiries/{enquiry_id}/costing-diagnosis")
def costing_diagnosis(enquiry_id: str):
    """Why an enquiry has no result (or that it now costs). {state: "costed"|"missing", missing: [engine
    field names], message}. Read-only: nothing is saved, so a still-uncosted enquiry stays uncosted until
    the owner supplies the missing details through POST .../recost. 404 unknown enquiry."""
    s = get_store()
    if s.get_enquiry(enquiry_id) is None:
        raise HTTPException(404, f"unknown enquiry {enquiry_id}")
    if s.get_result(enquiry_id) is not None:
        current = recost_enquiries(s, [enquiry_id], _today())
        if enquiry_id in current["results"]:
            if current["results"][enquiry_id].stale_rate_ids:
                return {"state": "missing", "missing": ["fresh_rates"],
                        "message": "Fresh supplier rates are needed before profitability can be shown."}
            return {"state": "costed", "missing": [], "message": "This enquiry has a current costing result."}
    res, _view = _dry_cost(s, enquiry_id)
    if res.ok:
        return {"state": "costable", "missing": [],
                "message": "This enquiry can be costed now; press Recalculate to save the result."}
    return {"state": "missing", "missing": _missing_from_error(res.error),
            "message": res.error or "not costed yet"}


@app.post("/enquiries/{enquiry_id}/recost")
def recost_one(enquiry_id: str, body: RecostIn):
    """Recalculate ONE existing enquiry in place (no duplicate is ever created): apply the owner's missing
    details, then cost through the agent's cost_enquiry tool (same recipe lookup, screening and engine as
    the agent path) and persist the result. 422 with the still-missing fields when it cannot be costed yet
    (nothing is drafted or sent); the enquiry keeps any details the owner just supplied so the next retry
    only needs what is still missing."""
    s = get_store()
    enquiry = s.get_enquiry(enquiry_id)
    if enquiry is None:
        raise HTTPException(404, f"unknown enquiry {enquiry_id}")
    updates = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    if body.outbound_freight_per_piece is not None and \
            (body.freight_payer or enquiry.freight_payer) != "seller":
        raise HTTPException(422, "outbound_freight_per_piece is only for enquiries where we pay freight "
                                 "(freight_payer 'seller'); leave it out when the buyer pays")
    if updates.get("freight_payer") == "buyer":
        updates["outbound_freight_per_piece"] = None
    if updates:
        enquiry = enquiry.model_copy(update=updates)
        s.add_enquiry(enquiry)  # upsert by id in both stores: same row, never a duplicate
    res, _view = _dry_cost(s, enquiry_id)
    if not res.ok:
        missing = _missing_from_error(res.error)
        detail = res.error or "could not be costed"
        if missing:
            detail += f" — still missing: {', '.join(missing)}"
        raise HTTPException(422, detail)
    s.save_result(_view.saved[enquiry_id])
    return s.get_result(enquiry_id).model_dump(mode="json")


@app.get("/enquiries/{enquiry_id}/price")
def price_at(enquiry_id: str, p: Decimal = Query(gt=0, allow_inf_nan=False)):
    """engine.price_check at price p on the stored result. Read-only: it evaluates a price (a red one too), it never
    drafts, approves or sends anything."""
    from engine import price_check
    s = get_store()
    r = _costed_result(s, enquiry_id)
    return price_check(r, p, s.settings()).model_dump(mode="json")


# ---------------- agent trace
@app.get("/runs")
def runs():
    if workspace_context.is_hosted() and workspace_context.require_scope().principal.role != workspace_context.OWNER:
        return [r.model_dump(mode="json", exclude={"final_text"}) for r in get_store().list_runs()]
    return [r.model_dump(mode="json") for r in get_store().list_runs()]  # newest first


@app.get("/runs/{run_id}/steps")
def run_steps(run_id: str):
    if workspace_context.is_hosted() and workspace_context.require_scope().principal.role != workspace_context.OWNER:
        return []  # tool payloads and summaries can contain the owner's pricing floor
    return [st.model_dump(mode="json") for st in get_store().steps_for(run_id)]


@app.get("/owner/outbox")
def owner_outbox():
    return get_store().owner_messages(50)  # the last 50, oldest first


# ---------------- live market benchmark (CommodityPriceAPI)
@app.get("/market")
def market(symbol: str | None = None):
    """Owner-only benchmark for the Rate book screen. 503 with the reason when not configured or unavailable."""
    from agent.tools.market_tools import MarketIn, market_price
    res = market_price(MarketIn(symbol=symbol), None)
    if not res.ok:
        raise HTTPException(503, res.error)
    return res.data


# ---------------- settings
def _settings_out(settings: Settings) -> dict:
    """Settings for the dashboard: owner_phone masked (last 4 digits), "" when no owner is set."""
    out = settings.model_dump(mode="json")
    out["owner_phone"] = whatsapp.mask_phone(settings.owner_phone) if settings.owner_phone else ""
    return out


@app.get("/settings")
def get_settings():
    return _settings_out(get_store().settings())


# Settings the engine reads when it costs an enquiry (engine/cost.py). cost_of_money is not used yet (terms cost 0).
COSTING_FIELDS = ("workshop_city", "floor_pct", "cushion_pct", "target_pct", "stretch_pct", "buffer_volatile",
                  "buffer_verbal_freight", "draft_wastage")


def costing_changed(old: Settings, new: Settings) -> list[str]:
    """The costing settings whose value changed (compared as Decimal: "0.20" == "0.2")."""
    return [f for f in COSTING_FIELDS if getattr(old, f) != getattr(new, f)]


@app.put("/settings")
def put_settings(body: dict = Body(...)):
    """Updates the pricing settings. The body may hold all fields (GET's body) or only the ones to change; the
    result is validated as a whole with the engine's rules (Settings) and saved only if valid: a 422 changes
    nothing. Unknown keys are refused. owner_phone is never taken from the request: the store keeps the configured
    owner number (OWNER_PHONE), so the masked value from GET can be sent back. Not authentication: the API is
    local-only."""
    s = get_store()
    unknown = sorted(set(body) - set(Settings.model_fields))
    if unknown:
        raise HTTPException(422, f"unknown setting(s): {', '.join(unknown)}")
    current = s.settings()
    changes = {k: v for k, v in body.items() if k != "owner_phone"}
    try:
        new = Settings.model_validate(current.model_dump() | changes)
    except ValidationError as e:
        raise HTTPException(422, "; ".join(f"{'.'.join(map(str, err['loc'])) or 'settings'}: "
                                           f"{err['msg'].removeprefix('Value error, ')}" for err in e.errors()))
    results = []
    if costing_changed(current, new):  # every costed enquiry is re-costed with the new settings first
        costed = [e.id for e in s.list_enquiries() if s.get_result(e.id) is not None]
        out = recost_enquiries(s, costed, _today(), new)
        if out["failed"]:
            raise HTTPException(422, "Settings not changed: these costed enquiries could not be re-costed with "
                                     "them, so their results would be out of date: " +
                                     "; ".join(f"{eid}: {why}" for eid, why in out["failed"].items()) +
                                     ". Fix what is missing (e.g. confirm a fresh rate) and save again.")
        results = list(out["results"].values())
    if not s.save_settings_and_results(current, new, results):
        raise HTTPException(409, "Settings not changed: they were changed by someone else meanwhile. "
                                 "Reload the settings and save again.")
    return _settings_out(s.settings())


class _Prospective:
    """The store as cost_enquiry_tool sees it during a re-cost: proposed settings in, results kept here instead of
    being saved. Every other read goes to the real store; nothing is written to it."""

    def __init__(self, store, settings: Settings):
        self._store, self._settings, self.saved = store, settings, {}

    def settings(self):
        return self._settings

    def save_result(self, result):
        self.saved[result.enquiry_id] = result

    def __getattr__(self, name):
        if name in ("save_settings", "save_settings_and_results", "add_enquiry", "add_approval", "add_rate",
                    "decide_rate", "decide_approval", "outbox_owner", "save_run", "add_step", "add_note"):
            raise AttributeError(f"a re-cost never calls {name}")
        return getattr(self._store, name)


def recost_enquiries(store, enquiry_ids, today: date, settings: Settings | None = None) -> dict:
    """Cost stored enquiries again with `settings` (default: the stored ones) and today's rate book, through the
    agent's own cost_enquiry tool (the same recipe lookup, rate screening and party names; no LLM, extraction,
    approval or message). Writes nothing: returns {"results": {id: EnquiryResult}, "failed": {id: reason}}."""
    from agent.registry import ToolContext
    from agent.tools.math_tools import CostIn, cost_enquiry_tool
    view = _Prospective(store, settings or store.settings())
    ev = AgentEvent(id="settings_recost", kind=EventKind.enquiry_created,
                    created_at=datetime.combine(today, datetime.min.time()))
    ctx = ToolContext(run_id="settings_recost", event=ev, store=view, llm=None, settings=view.settings(),
                      seen_numbers=set())
    failed = {}
    for eid in enquiry_ids:
        res = cost_enquiry_tool(CostIn(enquiry_id=eid), ctx)
        if not res.ok:
            failed[eid] = res.error
    return {"results": {eid: view.saved[eid] for eid in enquiry_ids if eid in view.saved}, "failed": failed}


# ---------------- alerts
def _month_after(month: str) -> datetime:
    y, m = map(int, month.split("-"))
    return datetime(y + m // 12, m % 12 + 1, 1)


@app.get("/alerts")
def alerts(material: str | None = None):
    """Alerts from stored data, oldest first (then by id). Never mocked, no market API call.
    stale_rate: each owner-confirmed, not rejected rate (every stored material, or only `material`) and, without a
    material filter, each confirmed freight rate whose valid_until is before today; created_at = the day it became
    stale. price_move: engine.cost.price_moves on the stored monthly price history; a change at or above
    Settings.price_move_threshold_pct (either direction); created_at = the first day after that month."""
    from engine.cost import price_moves
    from shared.models import Alert
    s, today = get_store(), _today()
    names = s.materials() if material is None else [material]
    out = []
    threshold = s.settings().price_move_threshold_pct
    history = s.price_history()
    for m in sorted({h["material"] for h in history if material is None or h["material"].lower() == material.lower()},
                    key=str.lower):
        source = {h["month"]: h["source"] for h in history if h["material"] == m}
        prev = None
        for mv in price_moves(history, m):
            if mv["change_pct"] is not None and abs(mv["change_pct"]) >= threshold:
                out.append(Alert(
                    id=f"price_move:{m}:{mv['month']}", kind="price_move", created_at=_month_after(mv["month"]),
                    message=f"{m}: average rate {'up' if mv['change_pct'] > 0 else 'down'} "
                            f"{abs(mv['change_pct']) * 100:.2f}% in {mv['month']} (Rs {prev}/kg to "
                            f"Rs {mv['avg_rate_per_kg']}/kg; source {source[mv['month']]})."))
            prev = mv["avg_rate_per_kg"]
    stale_pool = [r for n in names for r in s.rates_for(n)] + (s.freight_rates() if material is None else [])
    for r in stale_pool:
        if r.valid_until >= today:
            continue
        party = s.get_party(r.party_id)
        who = party.name if party else r.party_id
        what = (f"{r.material} rate Rs {r.rate_per_kg_ex_gst}/kg" if hasattr(r, "material")
                else f"freight rate {r.route_from} to {r.route_to}")
        out.append(Alert(id=f"stale_rate:{r.id}", kind="stale_rate",
                         message=f"{who}: {what} expired on {r.valid_until}. Ask for a fresh rate before quoting.",
                         created_at=datetime.combine(r.valid_until + timedelta(days=1), datetime.min.time())))
    out.sort(key=lambda a: (a.created_at, a.id))
    return [a.model_dump(mode="json") for a in out]


# ---------------- demo fallback (T4.1)
class SimIn(BaseModel):
    from_phone: str
    text: str | None = None
    media_id: str | None = None  # use a key of agent.evals.fixtures.FAKE_TRANSCRIPTS for voice


def simulation_enabled() -> bool:
    """Every /simulate route is open: SIMULATE_ENABLED=1 AND WhatsApp dry run (WHATSAPP_DRY_RUN is not "0") AND the
    cloud outbound mode (never in manual mode: simulated identities never mix with real recipients)."""
    return (os.getenv("SIMULATE_ENABLED") == "1" and whatsapp.is_dry_run()
            and whatsapp.outbound_mode() == "cloud")


def _require_simulation() -> None:
    """404 unless simulation_enabled(). These flags are not authentication: the API is unauthenticated, run it
    locally / privately only."""
    if not simulation_enabled():
        raise HTTPException(404)


@app.get("/capabilities")
def capabilities(response: Response):
    """What this server allows right now, for the dashboard to choose its controls. Each flag is the very predicate
    that gates its route, read per request (never cached: no-store). Switches only: no numbers, contacts or keys."""
    response.headers["Cache-Control"] = "no-store"
    return {"outbound_mode": whatsapp.outbound_mode(), "assisted_import": assisted.assisted_enabled(),
            "owner_instructions": assisted.owner_instructions_enabled(), "simulation": simulation_enabled(),
            "dry_run": whatsapp.is_dry_run(),
            # configured, not verified: no provider request is made to answer this
            "audio_import": assisted.audio_import_enabled()}


@app.post("/simulate/message")
def simulate(body: SimIn):
    """Same path as a real WhatsApp message (handle_inbound -> process_event), minus Meta. Text, or a voice note by
    media_id (fake transcript only when STT_PROVIDER=fake). The LLM is whatever is configured."""
    _require_simulation()
    # 503 before the raw input is stored. A real webhook message is already acknowledged to Meta and will not be
    # redelivered, so handle_inbound stores it first; there the failure is logged by the background task.
    require_agent()
    return whatsapp.handle_inbound(body.from_phone, body.text, body.media_id, channel="simulate")


class SimButtonIn(BaseModel):
    from_phone: str
    button_id: str  # confirm_rate:<rate id> | reject_rate:<rate id> | approve:<approval id> | reject:<approval id>


@app.post("/simulate/button")
def simulate_button(body: SimButtonIn):
    """The owner tapping a WhatsApp button, through the same deterministic handler (owner check, atomic decisions,
    every approval-time check, one send at most). Errors mirror the real outcome: 403 not the owner, 422 unsupported
    button or a refused message, 404 unknown rate, 409 already decided / conflict, 502 approved but not sent."""
    _require_simulation()
    out = whatsapp.handle_button(body.from_phone, body.button_id)  # 409/422 from approvals.decide are raised as-is
    if out["status_code"] != 200:
        raise HTTPException(out["status_code"], out.get("detail") or out.get("outcome") or "refused")
    return {k: v for k, v in out.items() if k != "status_code"}


@app.get("/simulate/outbox")
def simulate_outbox():
    """What the app would have sent on WhatsApp (dry-run sends only, oldest first, at most 200), for local work and
    the demo. Live sends are never shown."""
    _require_simulation()
    return whatsapp.simulated_outbox()
