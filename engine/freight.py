"""Transporter all-in cost. OWNER: Nipun. Day 2 (task N2.2)."""
from decimal import Decimal
from typing import Optional

from shared.models import FreightRate


def all_in_trip(f: FreightRate) -> Decimal:
    """trip + loading + unloading + waiting."""
    return f.trip_rate + f.loading + f.unloading + f.waiting


def per_kg(f: FreightRate, load_kg: Decimal) -> Decimal:
    """all_in_trip / ACTUAL load (not capacity). Not rounded: callers round at the very end.

    Raises ValueError for a load of zero or less, or above the truck's capacity.
    """
    if load_kg <= 0:
        raise ValueError(f"load_kg must be above 0, got {load_kg}")
    if load_kg > f.capacity_kg:
        raise ValueError(f"load_kg {load_kg} is above {f.party_id}'s capacity {f.capacity_kg}")
    return all_in_trip(f) / load_kg


def rank_transporters(
    rates: list[FreightRate],
    load_kg: Decimal,
    reliability: Optional[dict[str, Optional[Decimal]]] = None,
) -> list[tuple[FreightRate, Decimal]]:
    """Cheapest per kg first. Reliability (party_id -> 0-100) is a tie-break only:
    higher first, parties with no reliability last. Otherwise the input order is kept."""
    rel = reliability or {}
    priced = [(f, per_kg(f, load_kg)) for f in rates]

    def key(item: tuple[FreightRate, Decimal]):
        r = rel.get(item[0].party_id)
        return (item[1], r is None, -(r or Decimal("0")))

    return sorted(priced, key=key)
