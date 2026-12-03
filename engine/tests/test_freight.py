"""Freight: all-in trip, per kg on the ACTUAL load, transporter ranking (N2.2)."""
from datetime import date
from decimal import Decimal as D

import pytest

from engine.freight import all_in_trip, per_kg, rank_transporters
from shared.models import FreightRate


def fr(pid, trip, loading="0", unloading="0", waiting="0", capacity="1000"):
    return FreightRate(party_id=pid, route_from="Mandi", route_to="Unit", trip_rate=D(trip),
                       loading=D(loading), unloading=D(unloading), waiting=D(waiting),
                       capacity_kg=D(capacity), quoted_on=date(2026, 12, 1), valid_until=date(2026, 12, 31))


A = fr("tA", "1800", loading="100", unloading="100")
B = fr("tB", "1500", loading="300", unloading="200", waiting="200")


def test_all_in_trip_adds_every_extra():
    assert all_in_trip(A) == D("2000")
    assert all_in_trip(B) == D("2200")


def test_worked_example_per_kg_on_800_kg():
    assert per_kg(A, D("800")) == D("2.50")
    assert per_kg(B, D("800")) == D("2.75")


def test_part_empty_truck_divides_by_actual_load_not_capacity():
    # 2000 / 500 kg actually loaded = 4.00, not 2000 / 1000 capacity = 2.00
    assert per_kg(A, D("500")) == D("4.00")


def test_overloaded_truck_is_an_error():
    with pytest.raises(ValueError):
        per_kg(A, D("1200"))


@pytest.mark.parametrize("load", [D("0"), D("-1")])
def test_zero_or_negative_load_is_an_error_not_a_crash(load):
    with pytest.raises(ValueError):
        per_kg(A, load)


def test_rank_cheapest_per_kg_first():
    ranked = rank_transporters([B, A], D("800"))
    assert [f.party_id for f, _ in ranked] == ["tA", "tB"]
    assert [v for _, v in ranked] == [D("2.50"), D("2.75")]


def test_reliability_breaks_ties_only_and_unknown_goes_last():
    x, y, z = fr("x", "2000"), fr("y", "2000"), fr("z", "2000")
    cheap = fr("cheap", "1000")
    rel = {"x": D("70"), "y": D("95")}  # z has no reliability data
    ranked = rank_transporters([z, x, cheap, y], D("800"), reliability=rel)
    assert [f.party_id for f, _ in ranked] == ["cheap", "y", "x", "z"]


def test_rank_without_reliability_keeps_input_order_on_ties():
    x, y = fr("x", "2000"), fr("y", "2000")
    assert [f.party_id for f, _ in rank_transporters([x, y], D("800"))] == ["x", "y"]
