"""cost_enquiry, price points, light, walk-away, price_check (N3.1, N3.2) and engine edge cases (N4.2)."""
from datetime import date, datetime
from decimal import Decimal as D

import pytest

from engine.cost import cost_enquiry as _cost_enquiry, green_price, is_price_allowed, price_check, price_moves, screen_suspicious
from shared.models import Basis, Enquiry, EnquiryResult, FreightRate, Light, Missing, Rate, Recipe, Settings

S = Settings(workshop_city="Unit")
TODAY = date(2026, 12, 4)
RECIPE = Recipe(product="steel bracket", material="MS angle", kg_per_piece=D("0.8"), conversion_cost_per_piece=D("32"))


def cost_enquiry(*args, **kwargs):
    # The direct engine fixture supplies the same trusted supplier city as the store-backed tool.
    kwargs.setdefault("supplier_cities", {"far": "Mandi"})
    return _cost_enquiry(*args, **kwargs)


def rate(pid, r, basis=Basis.delivered, valid_until=date(2026, 12, 12), **kw):
    return Rate(id=f"r_{pid}", party_id=pid, material="MS angle", rate_per_kg_ex_gst=D(r), basis=basis,
                quoted_on=date(2026, 12, 1), valid_until=valid_until, **kw)


def truck(pid, trip, extras="0", verbal=True, capacity="1000", valid_until=date(2026, 12, 31)):
    return FreightRate(party_id=pid, route_from="Mandi", route_to="Unit", trip_rate=D(trip), loading=D(extras),
                       capacity_kg=D(capacity), is_verbal=verbal, quoted_on=date(2026, 12, 1),
                       valid_until=valid_until)


def enq(buyer_price="120", qty=500, **kw):
    return Enquiry(id="enq_demo", buyer_id="b_auto", product="steel bracket", qty=qty,
                   buyer_price=D(buyer_price) if buyer_price else None, created_at=datetime(2026, 12, 4, 10), **kw)


def point(res: EnquiryResult, name):
    return next(p for p in res.price_points if p.name == name)


# ---------------------------------------------------------------- the demo numbers (master plan, section 8)
def test_demo_sharma_voice_note_is_amber_at_120():
    """Sharma 84.20 delivered, said on a voice note (not firm) -> 3% steel buffer."""
    res = cost_enquiry(enq(), [rate("s_sharma", "84.20")], [], RECIPE, S, TODAY)
    assert res.expected_cost == D("99.36")  # 0.8 * 84.20 + 32
    assert res.worst_cost == D("101.38")  # 0.8 * 84.20 * 1.03 + 32
    assert res.walk_away == D("119.28") == point(res, "floor").price
    assert point(res, "suggested").price == D("126.73")
    assert point(res, "stretch").price == D("135.17")
    buyer = point(res, "buyer")
    assert buyer.light == Light.amber and res.light_at_buyer_price == Light.amber
    assert buyer.margin_pct == D("0.1552") and buyer.profit_per_piece == D("18.62")
    assert point(res, "suggested").light == Light.green
    assert res.best_supplier_id == "s_sharma" and res.best_transporter_id is None


def test_firm_written_rate_has_no_steel_buffer():
    res = cost_enquiry(enq(), [rate("s_sharma", "84.20", is_firm=True)], [], RECIPE, S, TODAY)
    assert res.worst_cost == res.expected_cost == D("99.36")
    assert res.light_at_buyer_price == Light.green


def test_non_volatile_material_has_no_steel_buffer():
    res = cost_enquiry(enq(), [rate("s", "84.20", is_volatile=False)], [], RECIPE, S, TODAY)
    assert res.worst_cost == D("99.36")


# ---------------------------------------------------------------- freight
def test_ex_works_takes_the_cheapest_transporter_for_the_whole_order():
    # 500 pcs * 0.8 = 400 kg in one trip: A = 2000/400 = 5.00/kg, B = 2200/400 = 5.50/kg
    res = cost_enquiry(enq(), [rate("far", "80", basis=Basis.ex_works, is_firm=True)],
                       [truck("tB", "1500", "700"), truck("tA", "1800", "200", verbal=False)], RECIPE, S, TODAY)
    assert res.best_transporter_id == "tA"
    assert res.expected_cost == D("100.00")  # 0.8 * (80 + 5) + 32
    assert res.worst_cost == D("100.00")  # written freight, firm steel: no buffers


def test_unrelated_cheaper_route_is_never_used_for_costing():
    # Inbound: supplier Mandi -> workshop Unit. The buyer's Ludhiana address is irrelevant.
    related = FreightRate(party_id="t_related", route_from="Mandi Gobindgarh", route_to="Unit",
                          trip_rate=D("1800"), loading=D("200"), capacity_kg=D("1000"), is_verbal=False,
                          quoted_on=date(2026, 12, 1), valid_until=date(2026, 12, 31))
    unrelated = FreightRate(party_id="t_cheap_far", route_from="Delhi", route_to="Jaipur",
                            trip_rate=D("500"), capacity_kg=D("1000"), is_verbal=False,
                            quoted_on=date(2026, 12, 1), valid_until=date(2026, 12, 31))
    res = cost_enquiry(enq(place="Ludhiana"), [rate("far", "80", basis=Basis.ex_works, is_firm=True)],
                       [unrelated, related], RECIPE, S, TODAY)
    assert res.best_transporter_id == "t_related"
    assert res.expected_cost == D("100.00")  # 0.8 * (80 + 2000/400) + 32: the RELATED trip, not the cheap one
    assert res.best_transporter_id == "t_related"


def test_only_unrelated_freight_is_missing_not_costed_on_the_wrong_route():
    unrelated = FreightRate(party_id="t_cheap_far", route_from="Delhi", route_to="Jaipur",
                            trip_rate=D("500"), capacity_kg=D("1000"), is_verbal=False,
                            quoted_on=date(2026, 12, 1), valid_until=date(2026, 12, 31))
    out = cost_enquiry(enq(place="Ludhiana"), [rate("far", "80", basis=Basis.ex_works, is_firm=True)],
                       [unrelated], RECIPE, S, TODAY)
    assert isinstance(out, Missing) and out.missing == ["freight_per_kg"]


def test_inbound_needs_known_supplier_and_workshop_cities():
    r = rate("far", "80", basis=Basis.ex_works)
    assert _cost_enquiry(enq(place="Buyer Town"), [r], [truck("tA", "1000")], RECIPE, S, TODAY).missing == ["supplier_city"]
    assert _cost_enquiry(enq(place="Buyer Town"), [r], [truck("tA", "1000")], RECIPE,
                         Settings(), TODAY, supplier_cities={"far": "Mandi"}).missing == ["workshop_city"]


def test_outbound_uses_workshop_to_buyer_and_explicit_cost_wins():
    outgoing = FreightRate(party_id="t_out", route_from="Unit", route_to="Buyer Town",
                           trip_rate=D("1000"), capacity_kg=D("1000"),
                           quoted_on=TODAY, valid_until=date(2026, 12, 31))
    incoming = truck("t_in", "100")
    e = enq(place="Buyer Town", freight_payer="seller", buyer_price=None)
    calculated = cost_enquiry(e, [rate("s", "85", is_firm=True)], [incoming, outgoing], RECIPE, S, TODAY)
    assert calculated.expected_cost == D("102.00")  # 0.8*85 + 32 + 1000/500
    explicit = cost_enquiry(e.model_copy(update={"outbound_freight_per_piece": D("3")}),
                            [rate("s", "85", is_firm=True)], [incoming, outgoing], RECIPE, S, TODAY)
    assert explicit.expected_cost == D("103.00")
    assert cost_enquiry(e, [rate("s", "85", is_firm=True)], [incoming], RECIPE, S, TODAY).missing == ["outbound_freight_per_piece"]


def test_delivered_supplier_does_not_take_inbound_transporter():
    out = cost_enquiry(enq(place="Buyer Town"), [rate("s", "85", is_firm=True)],
                       [truck("t_in", "1000")], RECIPE, S, TODAY)
    assert out.expected_cost == D("100.00") and out.best_transporter_id is None


def test_verbal_freight_gets_the_freight_buffer():
    res = cost_enquiry(enq(), [rate("far", "80", basis=Basis.ex_works, is_firm=True)],
                       [truck("tA", "1800", "200", verbal=True)], RECIPE, S, TODAY)
    assert res.worst_cost == D("100.20")  # freight 4.00/pc * 1.05


def test_big_order_needs_more_trips():
    # 2000 pcs * 0.8 = 1600 kg -> 2 trips of 2000 = 4000 / 1600 = 2.50/kg
    res = cost_enquiry(enq(qty=2000), [rate("far", "80", basis=Basis.ex_works, is_firm=True)],
                       [truck("tA", "1800", "200", verbal=False)], RECIPE, S, TODAY)
    assert res.expected_cost == D("98.00")  # 0.8 * 82.50 + 32


def test_ex_works_with_no_freight_at_all_is_missing():
    out = cost_enquiry(enq(), [rate("far", "80", basis=Basis.ex_works)], [], RECIPE, S, TODAY)
    assert isinstance(out, Missing) and out.missing == ["freight_per_kg"]


def test_stale_transporter_is_not_used():
    out = cost_enquiry(enq(), [rate("far", "80", basis=Basis.ex_works)],
                       [truck("tA", "1800", valid_until=date(2026, 12, 1))], RECIPE, S, TODAY)
    assert isinstance(out, Missing)


def test_delivered_supplier_beats_cheaper_ex_works():
    res = cost_enquiry(enq(), [rate("far", "80", basis=Basis.ex_works, freight_per_kg=D("5")),
                               rate("near", "84.20")], [], RECIPE, S, TODAY)
    assert res.best_supplier_id == "near"


def test_seller_pays_outbound_freight():
    res = cost_enquiry(enq(freight_payer="seller", outbound_freight_per_piece=D("2.50")),
                       [rate("s", "84.20", is_firm=True)], [], RECIPE, S, TODAY)
    assert res.expected_cost == D("101.86")
    assert any(c.label == "outbound freight" for c in res.breakdown)


def test_seller_pays_but_outbound_unknown_is_missing():
    out = cost_enquiry(enq(freight_payer="seller"), [rate("s", "84.20")], [], RECIPE, S, TODAY)
    assert out == Missing(missing=["outbound_freight_per_piece"])


# ---------------------------------------------------------------- recipe, quantity, rates
def test_draft_recipe_adds_extra_wastage():
    draft = RECIPE.model_copy(update={"confidence": "low"})
    res = cost_enquiry(enq(), [rate("s", "84.20", is_firm=True)], [], draft, S, TODAY)
    assert res.expected_cost == D("102.73")  # 0.84 kg * 84.20 + 32
    assert any("draft recipe" in w for w in res.warnings)


def test_zero_quantity_is_missing():
    assert isinstance(cost_enquiry(enq(qty=0), [rate("s", "84")], [], RECIPE, S, TODAY), Missing)


def test_no_rate_for_the_material_is_missing():
    other = rate("s", "84").model_copy(update={"material": "SS sheet"})
    assert cost_enquiry(enq(), [other], [], RECIPE, S, TODAY) == Missing(
        missing=["rates"], reason="no rate in the rate book for MS angle")


def test_gst_not_claimable_without_pct_is_missing():
    out = cost_enquiry(enq(), [rate("s", "84", gst_claimable=False)], [], RECIPE, S, TODAY)
    assert out == Missing(missing=["gst_pct"])


def test_single_quote_warns():
    res = cost_enquiry(enq(), [rate("s", "84.20")], [], RECIPE, S, TODAY)
    assert "single quote, no comparison" in res.warnings


# ---------------------------------------------------------------- stale rates (G8 input)
def test_stale_rate_that_would_have_been_best_blocks_via_stale_ids():
    res = cost_enquiry(enq(), [rate("s_sharma", "84.20"), rate("s_old", "80", valid_until=date(2026, 11, 27))],
                       [], RECIPE, S, TODAY)
    assert res.best_supplier_id == "s_sharma"
    assert res.stale_rate_ids == ["r_s_old"]


def test_stale_rate_that_is_dearer_is_only_a_warning():
    res = cost_enquiry(enq(), [rate("s_sharma", "84.20"), rate("s_gupta", "86", valid_until=date(2026, 11, 27))],
                       [], RECIPE, S, TODAY)
    assert res.stale_rate_ids == []
    assert any("stale rates skipped: r_s_gupta" in w for w in res.warnings)


def test_all_rates_stale_still_costs_but_lists_them():
    res = cost_enquiry(enq(), [rate("a", "84", valid_until=date(2026, 12, 1)),
                               rate("b", "85", valid_until=date(2026, 12, 2))], [], RECIPE, S, TODAY)
    assert res.best_supplier_id == "a"
    assert res.stale_rate_ids == ["r_a", "r_b"]


def test_rate_valid_until_today_is_fresh():
    res = cost_enquiry(enq(), [rate("a", "84", valid_until=TODAY)], [], RECIPE, S, TODAY)
    assert res.stale_rate_ids == []


# ---------------------------------------------------------------- reasons and options
def test_amber_explains_and_offers_fixes():
    res = cost_enquiry(enq(), [rate("s_sharma", "84.20")], [], RECIPE, S, TODAY)
    assert any("biggest cost is steel" in r for r in res.reasons)
    assert any("3% buffer on steel" in r for r in res.reasons)
    assert f"Rs {green_price(res.worst_cost, S)} per piece makes it green" in res.options
    assert any("firm written rate" in o for o in res.options)


def test_switch_transporter_option_when_supplier_freight_is_dearer():
    res = cost_enquiry(enq(), [rate("far", "84", basis=Basis.ex_works, freight_per_kg=D("8"))],
                       [truck("tA", "1800", "200")], RECIPE, S, TODAY)
    assert res.light_at_buyer_price == Light.red
    assert any("switch to the cheapest transporter (tA" in o for o in res.options)


def test_green_has_no_reasons():
    res = cost_enquiry(enq(buyer_price="140"), [rate("s", "84.20", is_firm=True)], [], RECIPE, S, TODAY)
    assert res.light_at_buyer_price == Light.green and res.reasons == [] and res.options == []


def test_no_buyer_price_means_no_buyer_point():
    res = cost_enquiry(enq(buyer_price=None), [rate("s", "84.20")], [], RECIPE, S, TODAY)
    assert [p.name for p in res.price_points] == ["floor", "suggested", "stretch"]
    assert res.light_at_buyer_price is None


def test_green_price_really_is_green():
    w = D("101.38")
    p = green_price(w, S)
    assert price_check_result(w, p).light == Light.green
    assert price_check_result(w, p - D("0.01")).light != Light.green


# ---------------------------------------------------------------- price_check (slider + agent tool)
def price_check_result(worst, price):
    res = EnquiryResult(enquiry_id="e", expected_cost=worst, worst_cost=worst, breakdown=[], price_points=[],
                        walk_away=D("0"))
    return price_check(res, price, S)


@pytest.mark.parametrize("price,light", [(D("126.73"), Light.green), (D("120"), Light.amber), (D("110"), Light.red)])
def test_price_check_moves_the_light(price, light):
    assert price_check_result(D("101.38"), price).light == light


def test_price_check_zero_price_is_an_error():
    with pytest.raises(ValueError):
        price_check_result(D("101.38"), D("0"))


# ---------------------------------------------------------------- N4.2 edge cases
HISTORY = [{"material": "MS angle", "month": "2026-09", "avg_rate_per_kg": "77.10"},
           {"material": "MS angle", "month": "2026-10", "avg_rate_per_kg": "78.40"},
           {"material": "MS angle", "month": "2026-11", "avg_rate_per_kg": "77.90"}]


def test_suspiciously_low_rate_is_flagged_and_never_best():
    # 3-month average 77.80; 20% under = 62.24
    kept, warnings = screen_suspicious([rate("s_sharma", "84.20"), rate("s_cheap", "60")], HISTORY, "MS angle")
    assert [r.party_id for r in kept] == ["s_sharma"]
    assert warnings[0].startswith("check this rate: r_s_cheap")
    res = cost_enquiry(enq(), kept, [], RECIPE, S, TODAY)
    assert res.best_supplier_id == "s_sharma"


def test_normal_rate_is_not_flagged():
    kept, warnings = screen_suspicious([rate("s", "70")], HISTORY, "MS angle")
    assert len(kept) == 1 and warnings == []


def test_no_history_flags_nothing():
    kept, warnings = screen_suspicious([rate("s", "10")], [], "MS angle")
    assert len(kept) == 1 and warnings == []


def test_buyer_counter_below_floor_is_always_red():
    res = cost_enquiry(enq(buyer_price="119.26"), [rate("s_sharma", "84.20")], [], RECIPE, S, TODAY)
    assert res.light_at_buyer_price == Light.red
    assert "the buyer's price is below the walk-away price" in res.reasons


def test_price_moves_month_on_month():
    moves = price_moves(HISTORY, "MS angle")
    assert [m["month"] for m in moves] == ["2026-09", "2026-10", "2026-11"]
    assert moves[0]["change_pct"] is None
    assert moves[1]["change_pct"] == D("0.0169")  # 77.10 -> 78.40
    assert moves[2]["change_pct"] == D("-0.0064")  # 78.40 -> 77.90


# ---------------------------------------------------------------- newer quote replaces older (found in the live run)
def test_newer_rate_from_same_supplier_replaces_older():
    old_firm = rate("s_sharma", "84.20", is_firm=True)
    new_voice = rate("s_sharma", "84.20").model_copy(update={"quoted_on": TODAY})
    res = cost_enquiry(enq(), [old_firm, new_voice], [], RECIPE, S, TODAY)
    # the demo numbers: only the new, not-firm voice-note rate counts
    assert res.worst_cost == D("101.38") and res.walk_away == D("119.28")
    assert res.light_at_buyer_price == Light.amber


def test_other_suppliers_are_kept():
    from engine.cost import latest_per_supplier
    a, b = rate("s_a", "84"), rate("s_b", "83")
    assert latest_per_supplier([a, b]) == [a, b]


@pytest.mark.parametrize("rate_value, firm, expected_floor", [
    ("84.20", False, D("119.28")),  # observed demo: W = 101.38
    ("66.25", True, D("100.00")),   # W = 85.00: exact paisa boundary
    ("87.50", True, D("120.00")),   # W = 102.00: exact paisa boundary
    ("84.20", True, D("116.90")),   # W = 99.36: fractional paisa floor
])
def test_actual_costing_floor_is_the_first_allowed_paisa(rate_value, firm, expected_floor):
    result = cost_enquiry(enq(), [rate("s", rate_value, is_firm=firm)], [], RECIPE, S, TODAY)
    assert isinstance(result, EnquiryResult)
    floor = result.walk_away
    below = floor - D("0.01")
    assert floor == expected_floor == point(result, "floor").price
    assert (floor - result.worst_cost) / floor >= S.floor_pct
    assert (below - result.worst_cost) / below < S.floor_pct
    assert price_check(result, floor, S).light == Light.amber
    assert price_check(result, below, S).light == Light.red
    assert is_price_allowed(result, floor)
    assert not is_price_allowed(result, below)
