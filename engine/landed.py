"""Landed cost per kg and supplier ranking. OWNER: Nipun. Day 2 (task N2.3)."""
from decimal import Decimal
from typing import Optional, Union

from shared.models import Basis, CostLine, Missing, Rate

ZERO = Decimal("0")


def gst_per_kg(rate: Rate) -> Optional[Decimal]:
    """GST amount per kg on the ex-GST base rate, or None when the percentage is unknown (never guessed)."""
    if rate.gst_pct is None:
        return None
    return rate.rate_per_kg_ex_gst * rate.gst_pct / Decimal("100")


def gross_landed_per_kg(
    rate: Rate, freight_per_kg: Optional[Decimal]
) -> Union[tuple[Decimal, list[CostLine]], Missing]:
    """Gross landed cost per kg INCLUDING GST whatever the recoverability treatment is.

    = base ex GST + applicable freight (ex_works only) + loading + GST amount. This is the figure a
    display shows next to the GST line; the EFFECTIVE costing rate (landed_per_kg) differs from it only
    when the owner has said the GST is claimable. Missing exactly when landed_per_kg is. Implemented
    through landed_per_kg's breakdown so the two can never disagree on freight/loading.
    """
    res = landed_per_kg(rate, freight_per_kg)
    if isinstance(res, Missing):
        return res
    total, breakdown = res
    if rate.gst_claimable:
        gst = gst_per_kg(rate)
        if gst is not None:
            total = total + gst
    return total, breakdown


def landed_per_kg(
    rate: Rate, freight_per_kg: Optional[Decimal]
) -> Union[tuple[Decimal, list[CostLine]], Missing]:
    """rate_ex_gst + freight (ex_works only) + loading + terms(=0 in hackathon) (+GST if not claimable).

    Freight for ex_works uses rate.freight_per_kg if set, else the passed freight_per_kg. A delivered
    rate never gets inbound freight added again. The breakdown always carries the GST line when the
    percentage is known (labelled claimable or not); a claimable GST line is shown for transparency but
    is NOT part of the total, a non-claimable one is. That total is the effective costing rate.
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

    gst = gst_per_kg(rate)
    if not rate.gst_claimable and gst is None:
        missing.append("gst_pct")  # never assume 18%

    if missing:
        return Missing(missing=missing)

    breakdown = [
        CostLine(label="material ex GST", per_piece=rate.rate_per_kg_ex_gst),
        CostLine(label="freight", per_piece=freight),
        CostLine(label="loading", per_piece=rate.loading_per_kg),
        CostLine(label="terms not included", per_piece=ZERO),
    ]
    if gst is not None:
        # Always shown when the percentage is known, so GST is never silently invisible. Only a
        # non-claimable GST enters the effective costing total (and gross_landed_per_kg adds a
        # claimable one back for display).
        label = "GST (not claimable)" if not rate.gst_claimable else "GST (claimable, excluded from costing)"
        breakdown.append(CostLine(label=label, per_piece=gst))
    total = rate.rate_per_kg_ex_gst + freight + rate.loading_per_kg
    if not rate.gst_claimable and gst is not None:
        total += gst
    return total, breakdown


def rank_suppliers(rates: list[Rate], freight_per_kg: Optional[Decimal]) -> list[tuple[Rate, Decimal]]:
    """Cheapest landed first (stable on ties). Rates that come back Missing are left out:
    they cannot be compared without guessing, so the caller must ask the owner about them."""
    priced = []
    for r in rates:
        res = landed_per_kg(r, freight_per_kg)
        if not isinstance(res, Missing):
            priced.append((r, res[0]))
    return sorted(priced, key=lambda item: item[1])
