"""CommodityPriceAPI client and market_price tool. Offline: httpx.MockTransport, no key, no network."""
from datetime import date, datetime
from decimal import Decimal as D

import httpx

from agent import guardrails
from agent.llm import FakeLLM
from agent.loop import run_agent
from agent.market import CommodityPriceClient, MarketError, MarketQuote
from agent.registry import build_registry
from agent.store import InMemoryStore
from agent.tools import market_tools
from shared.models import AgentEvent, EventKind, Party, PartyType

LATEST = {"success": True, "timestamp": 1764835200, "rates": {"HRC-STEEL": 900.5},
          "metadata": {"HRC-STEEL": {"unit": "t", "quote": "USD"}}}


def client(handler, key="test-key", quote=""):
    return CommodityPriceClient(api_key=key, quote=quote, transport=httpx.MockTransport(handler))


def test_latest_sends_key_header_and_parses():
    seen = {}

    def h(req):
        seen["key"], seen["url"] = req.headers.get("x-api-key"), str(req.url)
        return httpx.Response(200, json=LATEST)
    q = client(h).latest("hrc-steel")
    assert isinstance(q, MarketQuote) and q.rate == D("900.5") and q.unit == "t" and q.currency == "USD"
    assert seen["key"] == "test-key" and "/rates/latest" in seen["url"] and "symbols=hrc-steel" in seen["url"]
    assert "quote=" not in seen["url"]  # Basic plan: no conversion asked


def test_quote_param_only_when_configured():
    urls = []

    def h(req):
        urls.append(str(req.url))
        return httpx.Response(200, json={**LATEST, "metadata": {"HRC-STEEL": {"unit": "t", "quote": "INR"}}})
    client(h, quote="INR").latest("HRC-STEEL")
    assert "quote=INR" in urls[0]


def test_latest_is_cached():
    calls = []

    def h(req):
        calls.append(1)
        return httpx.Response(200, json=LATEST)
    c = client(h)
    c.latest("HRC-STEEL"), c.latest("HRC-STEEL")
    assert len(calls) == 1  # every 2xx costs quota


def test_no_key_never_calls_the_api():
    def h(req):
        raise AssertionError("should not be called")
    out = client(h, key="").latest("HRC-STEEL")
    assert isinstance(out, MarketError) and out.code == "NOT_CONFIGURED"


def test_api_error_is_returned_not_raised():
    def h(req):
        return httpx.Response(403, json={"code": 403, "error": "LIMIT_REACHED", "message": "quota used"})
    out = client(h).latest("HRC-STEEL")
    assert isinstance(out, MarketError) and out.code == "LIMIT_REACHED"


def test_unresolved_symbol():
    def h(req):
        return httpx.Response(200, json={"success": True, "timestamp": 1, "rates": {}, "unresolved": {"XYZ": {}}})
    assert client(h).latest("XYZ").code == "SYMBOL_NOT_FOUND"


def test_network_error():
    def h(req):
        raise httpx.ConnectError("down")
    assert client(h).latest("HRC-STEEL").code == "NETWORK"


def test_historical_close():
    def h(req):
        assert "date=2026-11-01" in str(req.url)
        return httpx.Response(200, json={"success": True, "date": "2026-11-01",
                                         "rates": {"HRC-STEEL": {"date": "2026-10-31", "close": 880}}})
    assert client(h).historical_close("HRC-STEEL", date(2026, 11, 1)) == (date(2026, 10, 31), D("880"))


# ---------------------------------------------------------------- the tool
def test_tool_converts_with_configured_fx(monkeypatch):
    monkeypatch.setenv("MARKET_FX_INR_PER_USD", "84")
    res = market_tools.market_price(market_tools.MarketIn(), None, client(lambda r: httpx.Response(200, json=LATEST)))
    assert res.ok and res.data["rs_per_kg"] == "83.38" and res.data["currency"] == "USD"


def test_tool_without_fx_gives_native_price_only(monkeypatch):
    monkeypatch.delenv("MARKET_FX_INR_PER_USD", raising=False)
    res = market_tools.market_price(market_tools.MarketIn(), None, client(lambda r: httpx.Response(200, json=LATEST)))
    assert res.ok and res.data["rs_per_kg"] is None and "inr" in res.data["not_converted"].lower()


def test_tool_reports_unavailable():
    res = market_tools.market_price(market_tools.MarketIn(), None, client(lambda r: None, key=""))
    assert not res.ok and "NOT_CONFIGURED" in res.error


def test_market_tool_not_offered_on_supplier_messages_G1():
    assert "market_price" not in guardrails.allowed_tools("inbound_message", "supplier")
    assert "market_price" not in guardrails.allowed_tools("inbound_message", "buyer")
    assert "market_price" in guardrails.allowed_tools("owner_message", None)


def test_owner_asks_market_and_number_passes_G6(monkeypatch):
    monkeypatch.setenv("MARKET_FX_INR_PER_USD", "84")
    monkeypatch.setattr(market_tools, "get_market_client",
                        lambda: client(lambda r: httpx.Response(200, json=LATEST)))
    s = InMemoryStore(parties=[Party(id="b1", name="B", type=PartyType.buyer, phone="1")])
    llm = FakeLLM([{"tool": "market_price", "input": {}},
                   {"tool": "notify_owner", "input": {"text": "HRC steel is 900.5 USD per short ton, about Rs 83.38/kg."}},
                   {"text": "done"}])
    run_agent(AgentEvent(id="e", kind=EventKind.owner_message, text="steel market?", created_at=datetime(2026, 12, 4)),
              s, llm, build_registry())
    assert s.owner_outbox == ["HRC steel is 900.5 USD per short ton, about Rs 83.38/kg."]


def test_market_route(monkeypatch):
    from fastapi.testclient import TestClient
    from api.main import app
    monkeypatch.setenv("MARKET_FX_INR_PER_USD", "84")
    monkeypatch.setattr(market_tools, "get_market_client",
                        lambda: client(lambda r: httpx.Response(200, json=LATEST)))
    r = TestClient(app).get("/market")
    assert r.status_code == 200 and r.json()["rs_per_kg"] == "83.38"


def test_market_route_not_configured(monkeypatch):
    from fastapi.testclient import TestClient
    from api.main import app
    monkeypatch.setattr(market_tools, "get_market_client", lambda: client(lambda r: None, key=""))
    r = TestClient(app).get("/market")
    assert r.status_code == 503 and "NOT_CONFIGURED" in r.text
