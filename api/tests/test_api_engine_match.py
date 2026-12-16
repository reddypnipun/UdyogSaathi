"""N3.3: the numbers the API serves equal the engine's, to the paisa. OWNER: Nipun (pair task with Tarang).

An enquiry goes in through POST /enquiries, the agent's cost_enquiry tool costs it on the API's own store,
then /enquiries/{id}/result and /enquiries/{id}/price must match engine.cost_enquiry and engine.price_check
called directly on the same seed data, and the seed-only numbers in engine/tests/test_cost.py.
"""
import os

os.environ["USE_FAKE_LLM"] = "1"
os.environ["WHATSAPP_DRY_RUN"] = "1"

from datetime import date, datetime  # noqa: E402
from decimal import Decimal as D  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from agent.registry import ToolContext  # noqa: E402
from agent.tools.math_tools import CostIn, cost_enquiry_tool, find_recipe  # noqa: E402
from api.deps import get_store  # noqa: E402
from api.main import app  # noqa: E402
from engine import cost_enquiry, price_check  # noqa: E402
from shared.models import AgentEvent, EventKind  # noqa: E402

c = TestClient(app)
TODAY = date(2026, 12, 4)  # seed rates are valid until 2026-12-31


def _cost_through_api(body: dict) -> str:
    eid = c.post("/enquiries", json=body).json()["enquiry_id"]
    s = get_store()
    ev = AgentEvent(id="ev_t", kind=EventKind.enquiry_created, enquiry_id=eid,
                    created_at=datetime.combine(TODAY, datetime.min.time()))
    ctx = ToolContext(run_id="run_t", event=ev, store=s, llm=None, settings=s.settings(), seen_numbers=set())
    res = cost_enquiry_tool(CostIn(enquiry_id=eid), ctx)
    assert res.ok, res.error
    return eid


def test_api_result_equals_engine_to_the_paisa():
    eid = _cost_through_api({"buyer_id": "b_auto", "product": "steel brackets", "qty": 500, "place": "Pune",
                             "freight_payer": "buyer", "buyer_price": "120"})
    s = get_store()
    e = s.get_enquiry(eid)
    recipe = find_recipe(s, e.product)
    direct = cost_enquiry(e, s.rates_for(recipe.material), s.freight_rates(), recipe, s.settings(), TODAY)

    api = c.get(f"/enquiries/{eid}/result").json()
    assert D(api["expected_cost"]) == direct.expected_cost == D("99.36")  # seed-only, as in test_cost.py
    assert D(api["worst_cost"]) == direct.worst_cost
    assert D(api["walk_away"]) == direct.walk_away
    assert {p["name"]: D(p["price"]) for p in api["price_points"]} == {p.name: p.price for p in direct.price_points}

    for p in ("110", "120", "126.73"):
        via_api = c.get(f"/enquiries/{eid}/price", params={"p": p}).json()
        want = price_check(direct, D(p), s.settings())
        assert via_api["light"] == want.light.value
        assert D(via_api["profit_per_piece"]) == want.profit_per_piece
        assert D(via_api["margin_pct"]) == want.margin_pct


def test_price_below_walk_away_is_red_through_the_api():
    eid = _cost_through_api({"buyer_id": "b_auto", "product": "steel bracket", "qty": 500, "place": "Pune",
                             "freight_payer": "buyer", "buyer_price": "120"})
    assert c.get(f"/enquiries/{eid}/price", params={"p": "110"}).json()["light"] == "red"


def test_demo_numbers_through_the_api_after_sharma_voice_note(monkeypatch):
    """N3.3 runbook check: Sharma's new voice-note rate (not firm) confirmed through the API replaces his old firm
    seed rate, and the API serves the demo numbers: W 101.38, walk-away 119.28, suggested 126.73, amber at 120."""
    from shared.models import Basis, Rate
    import api.main
    monkeypatch.setattr(api.main, "_today", lambda: TODAY)
    s = get_store()
    voice = Rate(id="rate_voice_test", party_id="s_sharma", material="MS angle", rate_per_kg_ex_gst=D("84.20"),
                 gst_pct=D("18"), basis=Basis.delivered, quoted_on=TODAY, valid_until=date(2026, 12, 11),
                 is_firm=False, confirmed_by_owner=False)
    s.add_rate(voice)
    try:
        assert c.post("/rates/rate_voice_test/confirm").json()["ok"]
        eid = _cost_through_api({"buyer_id": "b_auto", "product": "steel bracket", "qty": 500, "place": "Pune",
                                 "freight_payer": "buyer", "buyer_price": "120"})
        api = c.get(f"/enquiries/{eid}/result").json()
        points = {p["name"]: D(p["price"]) for p in api["price_points"]}
        assert D(api["worst_cost"]) == D("101.38")
        assert D(api["walk_away"]) == D("119.28") == points["floor"]
        assert points["suggested"] == D("126.73")
        assert c.get(f"/enquiries/{eid}/price", params={"p": "119.27"}).json()["light"] == "red"
        assert c.get(f"/enquiries/{eid}/price", params={"p": "119.28"}).json()["light"] == "amber"
        assert api["light_at_buyer_price"] == "amber"
    finally:
        s.rates.remove(voice)
