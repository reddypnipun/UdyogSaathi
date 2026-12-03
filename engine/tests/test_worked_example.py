"""The worked example from the idea deck. Must be GREEN by Day 3, 12:00 (gate).
OWNER: Nipun. Run: pytest engine -q
"""
from datetime import date
from decimal import Decimal as D

import pytest

from engine.cost import light_for
from shared.models import Light, Settings

S = Settings()


def test_max_cost_material_and_landed_price():
    price = D("120")
    max_cost = price * (1 - S.floor_pct)
    assert max_cost == D("102.00")
    max_material = max_cost - D("32")
    assert max_material == D("70.00")
    assert (max_material / D("0.8")).quantize(D("0.01")) == D("87.50")


@pytest.mark.parametrize("worst,expected", [
    (D("99.60"), Light.green), (D("99.61"), Light.amber),
    (D("102.00"), Light.amber), (D("102.01"), Light.red),
])
def test_traffic_light_bands(worst, expected):
    assert light_for(worst, D("120"), S) == expected


def test_transporters_rank_a_first():
    from engine.freight import per_kg, rank_transporters
    from shared.models import FreightRate
    a = FreightRate(party_id="tA", route_from="Mandi", route_to="Unit", trip_rate=D("1800"),
                    loading=D("100"), unloading=D("100"), capacity_kg=D("1000"),
                    quoted_on=date(2026, 12, 1), valid_until=date(2026, 12, 31))
    b = FreightRate(party_id="tB", route_from="Mandi", route_to="Unit", trip_rate=D("1500"),
                    loading=D("300"), unloading=D("200"), waiting=D("200"), capacity_kg=D("1000"),
                    quoted_on=date(2026, 12, 1), valid_until=date(2026, 12, 31))
    assert per_kg(a, D("800")) == D("2.50")
    assert per_kg(b, D("800")) == D("2.75")
    assert rank_transporters([b, a], D("800"))[0][0].party_id == "tA"


def test_delivered_supplier_beats_cheaper_ex_works():
    from engine.landed import rank_suppliers
    from shared.models import Basis, Rate
    far = Rate(party_id="far", material="MS", rate_per_kg_ex_gst=D("80"), basis=Basis.ex_works,
               quoted_on=date(2026, 12, 1), valid_until=date(2026, 12, 31))
    near = Rate(party_id="near", material="MS", rate_per_kg_ex_gst=D("84.20"), basis=Basis.delivered,
                quoted_on=date(2026, 12, 1), valid_until=date(2026, 12, 31))
    ranked = rank_suppliers([far, near], freight_per_kg=D("5"))
    assert ranked[0][0].party_id == "near"
    assert dict((r.party_id, v) for r, v in ranked)["far"] == D("85.00")
