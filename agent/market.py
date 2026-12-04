"""CommodityPriceAPI client (live market prices). OWNER: Tarang.

Docs: https://commoditypriceapi.com/docs   Base URL: https://api.commoditypriceapi.com/v3
Auth: header `x-api-key`. Every 2xx response counts against the monthly quota (Basic plan: 8,000 calls), so
latest prices are cached for MARKET_CACHE_SECONDS.

Endpoints used:
  GET /rates/latest?symbols=HRC-STEEL[&quote=INR]   -> {"success", "timestamp", "rates": {SYM: n}, "metadata": {SYM: {"unit","quote"}}}
  GET /rates/historical?symbols=HRC-STEEL&date=YYYY-MM-DD -> {"success", "date", "rates": {SYM: {"open","high","low","close"}}}
`quote` (currency conversion, e.g. INR) works only on the Standard plan and above; on Basic, prices come in the
symbol's own currency (HRC-STEEL: USD per short ton, STEEL: CNY per tonne).

Never raises into the agent: returns MarketQuote or MarketError.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional

import httpx

BASE_URL = os.getenv("COMMODITY_PRICE_API_URL", "https://api.commoditypriceapi.com/v3")
CACHE_SECONDS = int(os.getenv("MARKET_CACHE_SECONDS", "600"))


@dataclass
class MarketQuote:
    symbol: str
    rate: Decimal
    unit: str  # e.g. "t" (short ton), "T" (metric ton)
    currency: str  # e.g. "USD", "CNY", "INR"
    as_of: datetime


@dataclass
class MarketError:
    code: str  # e.g. "NOT_CONFIGURED", "UNAUTHORIZED", "SYMBOL_NOT_FOUND", "LIMIT_REACHED", "NETWORK"
    message: str


class CommodityPriceClient:
    def __init__(self, api_key: Optional[str] = None, quote: Optional[str] = None,
                 transport: Optional[httpx.BaseTransport] = None):
        self.api_key = api_key if api_key is not None else os.getenv("COMMODITY_PRICE_API_KEY", "")
        self.quote = quote if quote is not None else os.getenv("COMMODITY_PRICE_QUOTE", "")
        self._http = httpx.Client(base_url=BASE_URL, timeout=10, transport=transport)
        self._cache: dict[str, tuple[float, MarketQuote]] = {}

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def _get(self, path: str, params: dict) -> dict | MarketError:
        if not self.configured:
            return MarketError("NOT_CONFIGURED", "COMMODITY_PRICE_API_KEY is not set")
        try:
            r = self._http.get(path, params=params, headers={"x-api-key": self.api_key})
        except httpx.HTTPError as e:
            return MarketError("NETWORK", f"{type(e).__name__}: {e}")
        try:
            body = r.json()
        except ValueError:
            return MarketError(f"HTTP_{r.status_code}", r.text[:200])
        if r.status_code >= 400 or not body.get("success", False):
            return MarketError(str(body.get("error") or f"HTTP_{r.status_code}"), str(body.get("message", ""))[:200])
        return body

    def latest(self, symbol: str) -> MarketQuote | MarketError:
        key = f"{symbol.upper()}|{self.quote}"
        hit = self._cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
            return hit[1]
        params = {"symbols": symbol}
        if self.quote:
            params["quote"] = self.quote
        body = self._get("/rates/latest", params)
        if isinstance(body, MarketError):
            return body
        sym = symbol.upper()
        if sym not in body.get("rates", {}):
            return MarketError("SYMBOL_NOT_FOUND", f"no rate for {symbol}: {body.get('unresolved', {})}")
        meta = body.get("metadata", {}).get(sym, {})
        q = MarketQuote(symbol=sym, rate=Decimal(str(body["rates"][sym])), unit=meta.get("unit", ""),
                        currency=meta.get("quote", ""),
                        as_of=datetime.fromtimestamp(body.get("timestamp", 0), tz=timezone.utc))
        self._cache[key] = (time.monotonic(), q)
        return q

    def historical_close(self, symbol: str, on: date) -> tuple[date, Decimal] | MarketError:
        """Closing price on a date (the API falls back to the last earlier rate and returns that date)."""
        body = self._get("/rates/historical", {"symbols": symbol, "date": on.isoformat()})
        if isinstance(body, MarketError):
            return body
        row = body.get("rates", {}).get(symbol.upper())
        if not row or row.get("close") is None:
            return MarketError("DATA_NOT_FOUND", f"no historical rate for {symbol} on {on}")
        return date.fromisoformat(row.get("date") or body.get("date") or on.isoformat()), Decimal(str(row["close"]))
