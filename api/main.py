"""FastAPI app: WhatsApp webhook, dashboard REST API, approvals. OWNER: Tarang.

Run locally:  uvicorn api.main:app --reload --port 8000
Every route below is a contract Priyanshu's dashboard builds against (docs/CONTRACTS.md).
Routes marked TODO return mock data until the day noted.
"""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

load_dotenv()

from api import approvals, whatsapp  # noqa: E402
from api.deps import close_store, get_store, process_event  # noqa: E402
from shared.models import AgentEvent, EventKind, Settings  # noqa: E402


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Open (and seed) the store before the first request; a failure raises, so the server never starts serving or
    answers /health. Close it on shutdown (SqlStore releases its connections)."""
    get_store()
    try:
        yield
    finally:
        close_store()


app = FastAPI(title="UdyogSaathi API", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
app.include_router(whatsapp.router)
app.include_router(approvals.router)

MOCK = Path(__file__).parent.parent / "web" / "mock"


@app.get("/health")
def health():
    return {"ok": True, "time": datetime.now().isoformat()}


# ---------------- rate book
def _today() -> date:
    """Server date for the stale flag (tests pin it)."""
    return date.today()


def _rate_row(rate, store, today: date) -> dict:
    """A stored Rate plus the four Rate book fields of web/mock/rates.json (T2.4). Nothing is guessed:
    landed_per_kg is engine.landed.landed_per_kg rounded with r2, or null when the engine says it is Missing
    (e.g. ex-works with no freight on the rate: freight depends on the order). reliability is the party's stored
    value, null = new / no data. stale = valid_until before today, the same rule as the engine and lookup_rates."""
    from engine.landed import landed_per_kg
    from engine.money import r2
    from shared.models import Missing
    party = store.get_party(rate.party_id)
    landed = landed_per_kg(rate, None)
    return rate.model_dump(mode="json") | {
        "party_name": party.name if party else None,
        "landed_per_kg": None if isinstance(landed, Missing) else str(r2(landed[0])),
        "reliability": party.model_dump(mode="json")["reliability"] if party else None,
        "stale": rate.valid_until < today,
    }


@app.get("/rates")
def list_rates(material: str = "MS angle", include_unconfirmed: bool = True, include_rejected: bool = False):
    s, today = get_store(), _today()
    return [_rate_row(r, s, today) for r in s.rates_for(material, include_unconfirmed, include_rejected)]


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
    buyer_id: str | None = None
    product: str = "steel bracket"
    qty: int
    place: str
    freight_payer: str = "seller"
    buyer_price: Decimal | None = None


@app.post("/enquiries")
def create_enquiry(body: EnquiryIn):
    from shared.models import Enquiry
    s = get_store()
    e = Enquiry(id=s.new_id("enq"), created_at=datetime.now(), **body.model_dump())
    s.add_enquiry(e)
    run = process_event(AgentEvent(id=s.new_id("ev"), kind=EventKind.enquiry_created, enquiry_id=e.id,
                                   created_at=datetime.now()))
    return {"enquiry_id": e.id, "run_id": run.id if run else None}


@app.get("/enquiries/{enquiry_id}/result")
def enquiry_result(enquiry_id: str):
    r = get_store().get_result(enquiry_id)
    if not r:  # until Day 3 the dashboard can use the mock
        return json.loads((MOCK / "enquiry_result.json").read_text(encoding="utf-8"))
    return r.model_dump(mode="json", exclude={"walk_away"}) | {"walk_away": str(r.walk_away)}


@app.get("/enquiries/{enquiry_id}/price")
def price_at(enquiry_id: str, p: Decimal):
    from engine import price_check
    s = get_store()
    r = s.get_result(enquiry_id)
    if not r:
        raise HTTPException(404, "cost the enquiry first")
    return price_check(r, p, s.settings()).model_dump(mode="json")


# ---------------- agent trace
@app.get("/runs")
def runs():
    return [r.model_dump(mode="json") for r in get_store().list_runs()]  # newest first


@app.get("/runs/{run_id}/steps")
def run_steps(run_id: str):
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


@app.put("/settings")
def put_settings(body: Settings):
    """Updates the pricing settings. owner_phone is never taken from the request: the store keeps the configured
    owner number (OWNER_PHONE), so the masked value from GET can be sent back. Not authentication: the API is
    local-only."""
    s = get_store()
    if not (Decimal("0") < body.floor_pct < Decimal("0.6")):
        raise HTTPException(422, "floor must be between 0 and 60%")
    s.save_settings(body)
    return _settings_out(s.settings())


# ---------------- demo fallback (T4.1)
class SimIn(BaseModel):
    from_phone: str
    text: str | None = None
    media_id: str | None = None  # use a key of agent.evals.fixtures.FAKE_TRANSCRIPTS for voice


@app.post("/simulate/message")
def simulate(body: SimIn):
    """Same path as a real WhatsApp message, minus Meta. The demo's safety net."""
    return whatsapp.handle_inbound(body.from_phone, body.text, body.media_id, channel="simulate")


@app.get("/simulate/outbox")
def simulate_outbox():
    """What the app would have sent on WhatsApp (dry-run sends only, oldest first, at most 200), for local work and
    the demo. 404 unless SIMULATE_ENABLED=1 AND dry run (WHATSAPP_DRY_RUN is not "0"): live sends are never shown.
    These flags are not authentication: run the API locally only."""
    if os.getenv("SIMULATE_ENABLED") != "1" or not whatsapp.is_dry_run():
        raise HTTPException(404)
    return whatsapp.simulated_outbox()
