"""Exchange rates from Frankfurter (https://frankfurter.dev). OWNER: Tarang (client). Added by Nipun for the market price.

Free, no key, no quota. Rates are the European Central Bank's reference rates, published once a working day.
  GET https://api.frankfurter.dev/v1/latest?base=USD&symbols=INR -> {"amount": 1.0, "base": "USD", "date": "2026-12-04", "rates": {"INR": 92.98}}
Used only to show the market benchmark in Rs/kg. It never touches costing (costing uses confirmed supplier rates in Rs).

MARKET_FX_SOURCE: "frankfurter" (default) or "off". Tests set "off" (root conftest.py), so they never call the network.
Never raises into the agent: returns FxRate or None.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Optional

import httpx

BASE_URL = os.getenv("FRANKFURTER_API_URL", "https://api.frankfurter.dev/v1")
CACHE_SECONDS = int(os.getenv("MARKET_FX_CACHE_SECONDS", "21600"))  # 6 hours; the rate changes once a day


@dataclass
class FxRate:
    inr_per_unit: Decimal
    currency: str
    as_of: date
    source: str = "Frankfurter (ECB reference rate)"


class FrankfurterClient:
    def __init__(self, transport: Optional[httpx.BaseTransport] = None, enabled: Optional[bool] = None):
        self.enabled = enabled if enabled is not None else os.getenv("MARKET_FX_SOURCE", "frankfurter").lower() == "frankfurter"
        self._http = httpx.Client(base_url=BASE_URL, timeout=10, transport=transport)
        self._cache: dict[str, tuple[float, FxRate]] = {}

    def inr_per(self, currency: str) -> Optional[FxRate]:
        cur = currency.upper()
        if cur == "INR":
            return None  # nothing to convert
        if not self.enabled:
            return None
        hit = self._cache.get(cur)
        if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
            return hit[1]
        try:
            r = self._http.get("/latest", params={"base": cur, "symbols": "INR"})
            if r.status_code != 200:
                return None
            body = r.json()
            fx = FxRate(Decimal(str(body["rates"]["INR"])), cur, date.fromisoformat(body["date"]))
        except (httpx.HTTPError, ValueError, KeyError, TypeError, InvalidOperation):
            return None
        if fx.inr_per_unit <= 0:
            return None
        self._cache[cur] = (time.monotonic(), fx)
        return fx
