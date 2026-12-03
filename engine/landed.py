"""Landed cost per kg and supplier ranking. OWNER: Nipun. Day 2 (task N2.3)."""
from decimal import Decimal

from shared.models import CostLine, Rate


def landed_per_kg(rate: Rate, freight_per_kg: Decimal) -> tuple[Decimal, list[CostLine]]:
    """rate_ex_gst + freight (ex_works only) + loading + terms(=0 in hackathon) (+GST if not claimable).
    Returns (total, breakdown). TODO(Nipun, N2.3)"""
    raise NotImplementedError("N2.3")


def rank_suppliers(rates: list[Rate], freight_per_kg: Decimal) -> list[tuple[Rate, Decimal]]:
    """Cheapest landed first. TODO(Nipun, N2.3)"""
    raise NotImplementedError("N2.3")
