"""Rates & comparison, GST landed cost and enquiry recosting (live-MVP fixes).

Controlled acceptance fixture: MS brackets (recipe 0.8 kg/piece, conversion Rs 32), MS angle at
Rs 85/kg delivered with 18% GST extra, owner-corrected to non-recoverable, buyer pays outbound
freight, qty 500. Gross landed Rs 100.30/kg; manufacturing cost Rs 112.24/piece; floor margin 15%
with a 2pp cushion -> Rs 100 red (loss), Rs 130 red (below floor), Rs 134 amber, Rs 140 green.
Offline: FakeLLM, dry run, network blocked.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import httpx
import pytest
from fastapi.testclient import TestClient

import api.deps
import api.main
from agent.registry import ToolContext
from agent.store import InMemoryStore
from agent.tools.action_tools import DraftQuoteIn, draft_quote
from api import whatsapp
from shared.models import (AgentEvent, Basis, Enquiry, EventKind, FreightRate, Party, PartyType, Rate,
                           Recipe, Settings)

OWNER = "910000000099"
TODAY = date.today()
client = TestClient(api.main.app)


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k, v in {"WHATSAPP_DRY_RUN": "1", "USE_FAKE_LLM": "1", "OWNER_PHONE": OWNER,
                 "UNIT_NAME": "Acceptance Fabricators", "STT_PROVIDER": "fake"}.items():
        monkeypatch.setenv(k, v)

    def no_network(self, request):
        raise AssertionError("real network call attempted")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    whatsapp._clear_transport_log()
    yield
    whatsapp._clear_transport_log()


def _rate(**kw) -> Rate:
    base = dict(party_id="s_acc", material="MS angle", rate_per_kg_ex_gst=D("85"), gst_pct=D("18"),
                basis=Basis.delivered, quoted_on=TODAY - timedelta(days=1),
                valid_until=TODAY + timedelta(days=30), is_firm=True, confirmed_by_owner=True)
    return Rate(**{**base, **kw})


@pytest.fixture
def store(monkeypatch):
    material_rate = _rate()
    material_rate.id = "rate_acc"
    freight_rate = FreightRate(party_id="t_acc", route_from="Acceptance City", route_to="Buyer Town",
                               trip_rate=D("2000"), loading=D("150"), unloading=D("100"), waiting=D("50"),
                               capacity_kg=D("1000"), is_verbal=False,
                               quoted_on=TODAY - timedelta(days=1), valid_until=TODAY + timedelta(days=30),
                               confirmed_by_owner=False)
    freight_rate.id = "freight_acc"
    s = InMemoryStore(
        parties=[
            Party(id="s_acc", name="Acceptance Steel", type=PartyType.supplier, phone="910000000001"),
            Party(id="t_acc", name="Acceptance Transport", type=PartyType.transporter, phone="910000000002"),
            Party(id="b_acc", name="Acceptance Buyer", type=PartyType.buyer, phone="910000000003"),
        ],
        rates=[material_rate],
        freight=[freight_rate],
        recipes=[Recipe(product="steel bracket", material="MS angle", kg_per_piece=D("0.8"),
                        conversion_cost_per_piece=D("32"))],
        settings=Settings(),
    )
    monkeypatch.setattr(api.deps, "get_store", lambda: s)
    monkeypatch.setattr(api.main, "get_store", lambda: s)
    return s


def _enquiry(s, eid="enq_acc", **kw):
    base = dict(buyer_id="b_acc", product="MS brackets", qty=500, place="Buyer Town",
                freight_payer="buyer", created_at=datetime.now(timezone.utc))
    e = Enquiry(id=eid, **{**base, **kw})
    s.add_enquiry(e)
    return e


def _fix_gst_non_recoverable(rate_id="rate_acc"):
    r = client.post(f"/rates/{rate_id}/gst-treatment", json={"gst_claimable": False})
    assert r.status_code == 200, r.text
    return r.json()


# ---------------- Task 1: rates listing ----------------

def test_empty_material_search_lists_every_material(store):
    store.add_rate(_rate(party_id="s_acc", material="MS flat", rate_per_kg_ex_gst=D("70")))
    rows = client.get("/rates?include_unconfirmed=true").json()
    assert {r["material"] for r in rows} == {"MS angle", "MS flat"}
    flat = client.get("/rates?material=MS%20flat").json()
    assert {r["material"] for r in flat} == {"MS flat"}


def test_freight_rates_listed_and_owner_can_confirm(store):
    rows = client.get("/freight-rates?include_unconfirmed=true").json()
    assert len(rows) == 1
    row = rows[0]
    assert row["route_from"] == "Acceptance City" and row["route_to"] == "Buyer Town"
    assert row["trip_rate"] == "2000" and row["capacity_kg"] == "1000"
    assert row["additional_charges"] == "300.00" and row["total_trip_cost"] == "2300.00"
    assert row["confirmed_by_owner"] is False  # awaiting owner confirmation
    rid = row["id"]
    assert client.post(f"/rates/{rid}/confirm").status_code == 200
    assert store.get_rate(rid).confirmed_by_owner is True
    assert client.get("/freight-rates").json()[0]["confirmed_by_owner"] is True


# ---------------- Task 2: GST ----------------

def test_gst_breakdown_and_guarded_correction(store):
    store.rates[0].id = "rate_acc"
    row = client.get("/rates?material=MS angle").json()[0]
    # Base ex GST 85.00, GST 18% = 15.30, gross landed always 100.30; default (claimable) costing excludes GST.
    assert row["rate_per_kg_ex_gst"] == "85"
    assert row["gst_per_kg"] == "15.30"
    assert row["gross_landed_per_kg"] == "100.30"
    assert row["landed_per_kg"] == "85.00"
    assert row["freight_per_kg_applied"] == "0.00"  # delivered: no inbound freight added again

    out = _fix_gst_non_recoverable()
    assert out["previous_gst_claimable"] is True and out["gst_claimable"] is False
    row = client.get("/rates?material=MS angle").json()[0]
    assert row["landed_per_kg"] == "100.30"  # effective costing rate now includes the GST
    _fix_gst_non_recoverable()  # idempotent correction back is explicit too
    assert client.post("/rates/rate_acc/gst-treatment", json={"gst_claimable": True}).json()[
        "previous_gst_claimable"] is False


def test_gst_treatment_unknown_rate_and_freight_rate_refused(store):
    store.rates[0].id = "rate_acc"
    fid = store.freight[0].id or "rate_1"
    assert client.post("/rates/nope/gst-treatment", json={"gst_claimable": False}).status_code == 404
    assert client.post(f"/rates/{fid}/gst-treatment", json={"gst_claimable": False}).status_code == 404


# ---------------- Task 3: costing, profitability, recovery ----------------

def test_acceptance_costing_lights_and_g5(store):
    _enquiry(store)
    assert client.get("/enquiries/enq_acc/result").status_code == 409  # not costed yet
    store.rates[0].id = "rate_acc"
    _fix_gst_non_recoverable()

    r = client.post("/enquiries/enq_acc/recost", json={})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["expected_cost"] == "112.24" and res["worst_cost"] == "112.24"  # firm: no buffers
    lines = {c["label"]: c["per_piece"] for c in res["breakdown"]}
    assert lines["conversion"] == "32.00"
    assert any(str(v) in ("12.24",) and "GST" in k for k, v in lines.items())

    expect = {"100": ("red", "-12.24"), "130": ("red", "17.76"), "134": ("amber", None), "140": ("green", None)}
    for price, (light, profit) in expect.items():
        p = client.get(f"/enquiries/enq_acc/price?p={price}").json()
        assert p["light"] == light, (price, p)
        if profit:
            assert p["profit_per_piece"] == profit

    # G5: drafting a quote below the walk-away is blocked by the backend, loss-making included.
    ev = AgentEvent(id="ev_acc", kind=EventKind.owner_message,
                    created_at=datetime.now(timezone.utc))
    ctx = ToolContext(run_id="run_acc", event=ev, store=store, llm=None, settings=store.settings(),
                      seen_numbers=set())
    for price in ("100", "130"):
        out = draft_quote(DraftQuoteIn(enquiry_id="enq_acc", price_per_piece=D(price)), ctx)
        assert out.ok is False, (price, out)
        assert out.pending_approval_id is None
    assert store.list_approvals() == []
    ok = draft_quote(DraftQuoteIn(enquiry_id="enq_acc", price_per_piece=D("140")), ctx)
    assert ok.ok is True, ok


def test_seller_freight_missing_then_recost_without_duplicate(store):
    _enquiry(store, eid="enq_seller", freight_payer="seller")
    diag = client.get("/enquiries/enq_seller/costing-diagnosis").json()
    assert diag["state"] == "missing" and diag["missing"] == ["outbound_freight_per_piece"]

    bad = client.post("/enquiries/enq_seller/recost", json={})
    assert bad.status_code == 422 and "outbound_freight_per_piece" in bad.text

    before = len(store.list_enquiries())
    ok = client.post("/enquiries/enq_seller/recost", json={"outbound_freight_per_piece": "10"})
    assert ok.status_code == 200, ok.text
    assert len(store.list_enquiries()) == before  # recalculated in place, no duplicate
    assert store.get_enquiry("enq_seller").outbound_freight_per_piece == D("10")
    # default claimable GST here: 0.8*85 + 32 + 10 outbound = 110.00
    assert ok.json()["expected_cost"] == "110.00"
    assert client.get("/enquiries/enq_seller/costing-diagnosis").json()["state"] == "costed"


def test_gst_flip_after_costing_blocks_draft_on_stale_result(store):
    """Cost with GST recoverable (floor ~117.65), then the owner corrects the rate to non-recoverable.
    A draft at Rs 120 clears the STALE stored floor but not the fresh one (132.05): draft_quote must
    re-cost first, refuse, and leave the refreshed result stored — never proceed on outdated numbers."""
    _enquiry(store)
    store.rates[0].id = "rate_acc"
    res = client.post("/enquiries/enq_acc/recost", json={}).json()
    assert res["worst_cost"] == "100.00"  # claimable: GST excluded (0.8*85 + 32)

    _fix_gst_non_recoverable()  # owner correction AFTER the costing was saved
    ev = AgentEvent(id="ev_stale", kind=EventKind.owner_message, created_at=datetime.now(timezone.utc))
    ctx = ToolContext(run_id="run_stale", event=ev, store=store, llm=None, settings=store.settings(),
                      seen_numbers=set())
    blocked = draft_quote(DraftQuoteIn(enquiry_id="enq_acc", price_per_piece=D("120")), ctx)
    assert blocked.ok is False and blocked.pending_approval_id is None
    assert store.list_approvals() == []
    refreshed = client.get("/enquiries/enq_acc/result").json()
    assert refreshed["worst_cost"] == "112.24" and refreshed["walk_away"] == "132.05"
    # And a price that clears the FRESH floor drafts normally.
    ok = draft_quote(DraftQuoteIn(enquiry_id="enq_acc", price_per_piece=D("140")), ctx)
    assert ok.ok is True, ok


def test_result_and_slider_recost_current_inputs_without_llm(store, monkeypatch):
    _enquiry(store)
    assert client.post("/enquiries/enq_acc/recost", json={}).status_code == 200
    def no_llm(*args, **kwargs):
        raise AssertionError("a costing read called an LLM")
    monkeypatch.setattr(api.deps, "get_llm", no_llm)
    store.rates[0].rate_per_kg_ex_gst = D("90")
    assert client.get("/enquiries/enq_acc/result").json()["expected_cost"] == "104.00"
    store.save_recipe(Recipe(product="steel bracket", material="MS angle", kg_per_piece=D("1"),
                             conversion_cost_per_piece=D("32")))
    assert client.get("/enquiries/enq_acc/result").json()["expected_cost"] == "122.00"
    store.save_settings(store.settings().model_copy(update={"floor_pct": D("0.20")}))
    assert client.get("/enquiries/enq_acc/price?p=155").json()["light"] == "amber"
    assert store.get_result("enq_acc").expected_cost == D("100.00")  # read-only recost


def test_agent_price_check_refreshes_stale_saved_result(store):
    from agent.tools.math_tools import PriceIn, price_check_tool
    _enquiry(store)
    assert client.post("/enquiries/enq_acc/recost", json={}).status_code == 200
    _fix_gst_non_recoverable()
    ctx = ToolContext(run_id="price_current", event=AgentEvent(id="price_current", kind=EventKind.owner_message,
                      created_at=datetime.now(timezone.utc)), store=store, llm=None, settings=store.settings(),
                      seen_numbers=set())
    out = price_check_tool(PriceIn(enquiry_id="enq_acc", price_per_piece=D("120")), ctx)
    assert out.ok and out.data["light"] == "red"
    assert store.get_result("enq_acc").expected_cost == D("112.24")


def test_unavailable_current_rate_hides_old_profitability(store, monkeypatch):
    _enquiry(store)
    assert client.post("/enquiries/enq_acc/recost", json={}).status_code == 200
    monkeypatch.setattr(api.main, "_today", lambda: TODAY + timedelta(days=60))
    assert client.get("/enquiries/enq_acc/result").status_code == 409
    assert client.get("/enquiries/enq_acc/price?p=140").status_code == 409


def test_recost_works_without_any_llm(store, monkeypatch):
    """Deterministic recosting is independent of FakeLLM/Gemini: no LLM is constructed or called."""
    _enquiry(store, eid="enq_nollm", freight_payer="seller")
    def boom(*a, **kw):
        raise AssertionError("an LLM was constructed during recost")
    monkeypatch.setattr(api.deps, "get_llm", boom)
    monkeypatch.setattr(api.deps, "require_agent", boom)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("USE_FAKE_LLM", raising=False)
    diag = client.get("/enquiries/enq_nollm/costing-diagnosis")
    assert diag.status_code == 200 and diag.json()["missing"] == ["outbound_freight_per_piece"]
    ok = client.post("/enquiries/enq_nollm/recost", json={"outbound_freight_per_piece": "5"})
    assert ok.status_code == 200 and ok.json()["worst_cost"] == "105.00"


def test_set_gst_claimable_on_sql_store(tmp_path):
    from api.store_sql import SqlStore
    s = SqlStore(f"sqlite:///{(tmp_path / 'gst.db').as_posix()}", owner_phone=OWNER)
    try:
        r = _rate()
        r.id = "rate_sql"
        s.add_rate(r)
        assert s.set_gst_claimable("rate_sql", False) is True   # previous value returned
        assert s.get_rate("rate_sql").gst_claimable is False    # persisted in the row
        assert s.set_gst_claimable("rate_sql", True) is False
        assert s.set_gst_claimable("rate_nope", True) is None
    finally:
        s.close()


def test_workshop_city_uses_directory_default_and_persisted_owner_change(tmp_path):
    from api.store_sql import SqlStore
    url = f"sqlite:///{(tmp_path / 'city.db').as_posix()}"
    s = SqlStore(url, workshop_city="Pune")
    try:
        assert s.settings().workshop_city == "Pune"
        s.save_settings(s.settings().model_copy(update={"workshop_city": "Ludhiana"}))
    finally:
        s.close()
    reopened = SqlStore(url, workshop_city="Pune")
    try:
        assert reopened.settings().workshop_city == "Ludhiana"
    finally:
        reopened.close()


def test_recost_unknown_enquiry_404(store):
    assert client.post("/enquiries/enq_nope/recost", json={}).status_code == 404
    assert client.get("/enquiries/enq_nope/costing-diagnosis").status_code == 404
