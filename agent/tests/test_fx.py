"""Frankfurter exchange rates for the market benchmark. Offline: httpx.MockTransport, no network."""
from datetime import date
from decimal import Decimal as D

import httpx

from agent.fx import FrankfurterClient
from agent.market import CommodityPriceClient
from agent.tools import market_tools

LATEST = {"success": True, "timestamp": 1764835200, "rates": {"HRC-STEEL": 900.5},
          "metadata": {"HRC-STEEL": {"unit": "t", "quote": "USD"}}}
FX = {"amount": 1.0, "base": "USD", "date": "2026-12-04", "rates": {"INR": 84}}


def fx_client(handler):
    return FrankfurterClient(transport=httpx.MockTransport(handler), enabled=True)


def market(handler=lambda r: httpx.Response(200, json=LATEST)):
    return CommodityPriceClient(api_key="k", quote="", transport=httpx.MockTransport(handler))


def test_reads_inr_rate_and_date():
    seen = {}

    def h(req):
        seen["url"] = str(req.url)
        return httpx.Response(200, json=FX)
    fx = fx_client(h).inr_per("usd")
    assert fx.inr_per_unit == D("84") and fx.as_of == date(2026, 12, 4) and fx.currency == "USD"
    assert "base=USD" in seen["url"] and "symbols=INR" in seen["url"]


def test_cached():
    calls = []

    def h(req):
        calls.append(1)
        return httpx.Response(200, json=FX)
    c = fx_client(h)
    c.inr_per("USD"), c.inr_per("USD")
    assert len(calls) == 1


def test_failures_give_none_never_raise():
    def boom(req):
        raise httpx.ConnectError("down")
    assert fx_client(boom).inr_per("USD") is None
    assert fx_client(lambda r: httpx.Response(404, json={"message": "not found"})).inr_per("USD") is None
    assert fx_client(lambda r: httpx.Response(200, json={"rates": {}})).inr_per("USD") is None
    assert fx_client(lambda r: httpx.Response(200, json={**FX, "rates": {"INR": 0}})).inr_per("USD") is None


def test_off_and_inr_never_call():
    def h(req):
        raise AssertionError("no call expected")
    assert FrankfurterClient(transport=httpx.MockTransport(h), enabled=False).inr_per("USD") is None
    assert fx_client(h).inr_per("INR") is None


def test_tool_uses_live_rate_when_team_sets_none(monkeypatch):
    monkeypatch.delenv("MARKET_FX_INR_PER_USD", raising=False)
    monkeypatch.setattr(market_tools, "get_fx_client", lambda: fx_client(lambda r: httpx.Response(200, json=FX)))
    res = market_tools.market_price(market_tools.MarketIn(), None, market())
    assert res.ok and res.data["rs_per_kg"] == "83.38"  # same as a team-set 84
    assert res.data["inr_per_usd"] == "84" and "Frankfurter" in res.data["fx_source"] and "2026-12-04" in res.data["fx_source"]


def test_team_rate_wins_over_live(monkeypatch):
    monkeypatch.setenv("MARKET_FX_INR_PER_USD", "84")
    monkeypatch.setattr(market_tools, "get_fx_client", lambda: fx_client(lambda r: httpx.Response(200, json={**FX, "rates": {"INR": 99}})))
    res = market_tools.market_price(market_tools.MarketIn(), None, market())
    assert res.data["rs_per_kg"] == "83.38" and "set by the team" in res.data["fx_source"]


def test_tool_without_any_rate_says_not_converted(monkeypatch):
    monkeypatch.delenv("MARKET_FX_INR_PER_USD", raising=False)
    monkeypatch.setattr(market_tools, "get_fx_client", lambda: fx_client(lambda r: httpx.Response(503)))
    res = market_tools.market_price(market_tools.MarketIn(), None, market())
    assert res.ok and res.data["rs_per_kg"] is None and "fx_source" not in res.data
