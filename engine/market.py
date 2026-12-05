"""Market benchmark maths (pure). OWNER: Nipun.

Turns a commodity exchange price (e.g. CommodityPriceAPI `HRC-STEEL` in USD per short ton) into Rs per kg,
so the owner can compare supplier rates with the market. No network here: agent/market.py fetches the price.
Unknown stays unknown: if the price is not in INR and no INR exchange rate is configured, return Missing.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Optional

from shared.models import Missing

# kg per unit, for the unit symbols CommodityPriceAPI returns
KG_PER_UNIT = {
    "kg": Decimal("1"),
    "T": Decimal("1000"),  # metric ton (tonne)
    "MT": Decimal("1000"),
    "t": Decimal("907.18474"),  # short ton (US)
    "lb": Decimal("0.45359237"),
    "Lbs": Decimal("0.45359237"),
}


def rs_per_kg(rate: Decimal, unit: str, currency: str, inr_per_currency: Optional[Decimal] = None) -> Decimal | Missing:
    """Price per unit in `currency` -> Rs per kg. Not rounded: round at display time with engine.money.r2."""
    kg = KG_PER_UNIT.get(unit)
    if kg is None:
        return Missing(missing=["unit"], reason=f"unknown market unit '{unit}'")
    if rate <= 0:
        return Missing(missing=["rate"], reason="market price must be above 0")
    if currency.upper() == "INR":
        fx = Decimal("1")
    elif inr_per_currency is not None and inr_per_currency > 0:
        fx = inr_per_currency
    else:
        return Missing(missing=["inr_per_currency"],
                       reason=f"market price is in {currency}; set an INR exchange rate or use quote=INR")
    return Decimal(rate) * fx / kg
