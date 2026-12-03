"""Pricing, traffic light and the single entry point cost_enquiry(). OWNER: Nipun. Day 3 (N3.1-N3.3).

Formulas (see docs/CONTRACTS.md):
  C = kg_per_piece * best_landed + conversion + outbound_freight
  W = material*(1+buf_mat) + freight*(1+buf_freight) + conversion
  floor = W/(1-floor_pct)   (== walk-away, never leaves the system)
  suggested = W/(1-target_pct);  stretch = W/(1-stretch_pct)
  green if W <= p*(1-floor-cushion); amber if W <= p*(1-floor); else red
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from shared.models import (Enquiry, EnquiryResult, FreightRate, Light, Missing, PricePoint,
                           Rate, Recipe, Settings)


def light_for(worst: Decimal, price: Decimal, s: Settings) -> Light:
    if worst <= price * (1 - s.floor_pct - s.cushion_pct):
        return Light.green
    if worst <= price * (1 - s.floor_pct):
        return Light.amber
    return Light.red


def cost_enquiry(enquiry: Enquiry, rates: list[Rate], freight_rates: list[FreightRate],
                 recipe: Recipe, settings: Settings, today: date) -> EnquiryResult | Missing:
    """TODO(Nipun, N3.1-N3.2). Stale rate = valid_until < today -> stale_rate_ids + warning."""
    raise NotImplementedError("N3.1")


def price_check(result: EnquiryResult, price: Decimal, settings: Settings) -> PricePoint:
    """Profit/margin/light at any price p (dashboard slider + agent tool). TODO(Nipun, N3.2)"""
    raise NotImplementedError("N3.2")


def is_price_allowed(result: EnquiryResult, price: Decimal) -> bool:
    """Guardrail G5: the agent may never draft a quote below the walk-away (floor) price."""
    return Decimal(price) >= result.walk_away
