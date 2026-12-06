"""Market price tool: live steel benchmark from CommodityPriceAPI. OWNER: Tarang (client), Nipun (maths).

Read only, no side effect. The number goes to the owner as a benchmark; it never replaces a supplier's rate in
costing (only confirmed supplier rates do) and never goes to a buyer or supplier.
"""
from __future__ import annotations

import os
from decimal import Decimal
from functools import lru_cache
from typing import Optional

from pydantic import BaseModel, Field

from agent.fx import FrankfurterClient, FxRate
from agent.market import CommodityPriceClient, MarketError
from agent.registry import ToolContext, ToolSpec
from shared.models import Missing, ToolResult

DEFAULT_SYMBOL = os.getenv("MARKET_STEEL_SYMBOL", "HRC-STEEL")


class MarketIn(BaseModel):
    symbol: Optional[str] = Field(default=None, description="CommodityPriceAPI symbol, e.g. HRC-STEEL (hot-rolled "
                                  "coil, USD per short ton), STEEL (CNY per tonne), TIOC (iron ore 62% Fe). "
                                  "Leave empty for the default steel benchmark.")


@lru_cache
def get_market_client() -> CommodityPriceClient:
    return CommodityPriceClient()


@lru_cache
def get_fx_client() -> FrankfurterClient:
    return FrankfurterClient()


def _fx(currency: str) -> tuple[Optional[Decimal], Optional[str]]:
    """INR per unit of `currency` and where it came from. A rate the team sets (MARKET_FX_INR_PER_USD=84.10) wins;
    otherwise the live ECB reference rate from Frankfurter; otherwise None (the tool says "not converted")."""
    v = os.getenv(f"MARKET_FX_INR_PER_{currency.upper()}", "")
    if v:
        return Decimal(v), "set by the team (MARKET_FX_INR_PER_%s)" % currency.upper()
    live: Optional[FxRate] = get_fx_client().inr_per(currency)
    if live:
        return live.inr_per_unit, f"{live.source}, {live.as_of.isoformat()}"
    return None, None


def market_price(args: MarketIn, ctx: ToolContext, client: Optional[CommodityPriceClient] = None) -> ToolResult:
    from engine.market import rs_per_kg
    from engine.money import r2
    c = client or get_market_client()
    q = c.latest(args.symbol or DEFAULT_SYMBOL)
    if isinstance(q, MarketError):
        return ToolResult(ok=False, error=f"market price unavailable ({q.code}): {q.message}")
    fx, fx_source = _fx(q.currency)
    per_kg = rs_per_kg(q.rate, q.unit, q.currency, fx)
    data = {"symbol": q.symbol, "rate": str(q.rate), "unit": q.unit, "currency": q.currency,
            "as_of": q.as_of.isoformat(), "source": "CommodityPriceAPI",
            "rs_per_kg": None if isinstance(per_kg, Missing) else str(r2(per_kg)),
            "note": "international benchmark, not a supplier quote; never use it as a rate in costing"}
    if fx is not None and not isinstance(per_kg, Missing):
        data["inr_per_" + q.currency.lower()] = str(fx)
        data["fx_source"] = fx_source
    if isinstance(per_kg, Missing):
        data["not_converted"] = per_kg.reason
    return ToolResult(ok=True, data=data)


def register(reg) -> None:
    reg.register(ToolSpec("market_price", "Latest international market price for steel (or another commodity "
        "symbol) from CommodityPriceAPI, with Rs/kg when it can be converted. Use it when the owner asks how the "
        "market is moving or wants to sanity-check a supplier's rate. It is a benchmark only: it never replaces a "
        "confirmed supplier rate in costing and is never sent to a supplier or buyer.", MarketIn,
        lambda a, ctx: market_price(a, ctx), owner="Tarang"))
