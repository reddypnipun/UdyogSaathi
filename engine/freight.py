"""Transporter all-in cost. OWNER: Nipun. Day 2 (task N2.2)."""
from decimal import Decimal

from shared.models import FreightRate


def all_in_trip(f: FreightRate) -> Decimal:
    """trip + loading + unloading + waiting. TODO(Nipun, N2.2)"""
    raise NotImplementedError("N2.2")


def per_kg(f: FreightRate, load_kg: Decimal) -> Decimal:
    """all_in_trip / ACTUAL load (not capacity). TODO(Nipun, N2.2)"""
    raise NotImplementedError("N2.2")


def rank_transporters(rates: list[FreightRate], load_kg: Decimal) -> list[tuple[FreightRate, Decimal]]:
    """Cheapest per kg first; reliability is a tie-break only. TODO(Nipun, N2.2)"""
    raise NotImplementedError("N2.2")
