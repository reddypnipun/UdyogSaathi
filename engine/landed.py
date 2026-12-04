"""Landed cost per kg and supplier ranking. OWNER: Nipun. Day 2 (task N2.3)."""
from decimal import Decimal
from typing import Optional, Union

from shared.models import Basis, CostLine, Missing, Rate

ZERO = Decimal("0")


def landed_per_kg(
    rate: Rate, freight_per_kg: Optional[Decimal]
) -> Union[tuple[Decimal, list[CostLine]], Missing]:
    """rate_ex_gst + freight (ex_works only) + loading + terms(=0 in hackathon) (+GST if not claimable).

    Freight for ex_works uses rate.freight_per_kg if set, else the passed freight_per_kg.
    Returns (total, breakdown), or Missing if a needed number is unknown. CostLine.per_piece holds Rs/kg here.
    Not rounded: callers round at the very end.
    """
    missing: list[str] = []

    freight = ZERO
    if rate.basis == Basis.ex_works:
        f = rate.freight_per_kg if rate.freight_per_kg is not None else freight_per_kg
        if f is None:
            missing.append("freight_per_kg")
        else:
            freight = f

    gst = ZERO
    if not rate.gst_claimable:
        if rate.gst_pct is None:
            missing.append("gst_pct")  # never assume 18%
        else:
            gst = rate.rate_per_kg_ex_gst * rate.gst_pct / Decimal("100")

    if missing:
        return Missing(missing=missing)

    breakdown = [
        CostLine(label="material ex GST", per_piece=rate.rate_per_kg_ex_gst),
        CostLine(label="freight", per_piece=freight),
        CostLine(label="loading", per_piece=rate.loading_per_kg),
        CostLine(label="terms not included", per_piece=ZERO),
    ]
    if not rate.gst_claimable:
        breakdown.append(CostLine(label="GST (not claimable)", per_piece=gst))
    return sum((c.per_piece for c in breakdown), ZERO), breakdown


def rank_suppliers(rates: list[Rate], freight_per_kg: Optional[Decimal]) -> list[tuple[Rate, Decimal]]:
    """Cheapest landed first (stable on ties). Rates that come back Missing are left out:
    they cannot be compared without guessing, so the caller must ask the owner about them."""
    priced = []
    for r in rates:
        res = landed_per_kg(r, freight_per_kg)
        if not isinstance(res, Missing):
            priced.append((r, res[0]))
    return sorted(priced, key=lambda item: item[1])
