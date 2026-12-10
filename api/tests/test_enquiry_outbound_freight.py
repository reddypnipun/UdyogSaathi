"""POST /enquiries takes our outbound freight per piece when we pay freight (N1.3 contract decision, 2026-12-10).
Added by Nipun's Claude; OWNER of api/main.py: Tarang (to review). Offline: FakeLLM, no network."""
from __future__ import annotations

from decimal import Decimal as D

import httpx
import pytest
from fastapi.testclient import TestClient

import api.deps
import api.main

client = TestClient(api.main.app)
BODY = {"buyer_id": "b_auto", "product": "steel bracket", "qty": 500, "place": "Pune", "freight_payer": "seller",
        "buyer_price": "120"}


@pytest.fixture(params=["memory", "sql"])
def store(request, tmp_path, monkeypatch):
    for k, v in {"WHATSAPP_DRY_RUN": "1", "USE_FAKE_LLM": "1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    def no_network(self, req):
        raise AssertionError(f"real network call attempted to {req.url.host}")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    if request.param == "memory":
        s = api.deps._seeded_store()
    else:
        from api.store_sql import SqlStore
        s = SqlStore(f"sqlite:///{(tmp_path / 'outbound.db').as_posix()}", owner_phone="910000000099")
        s.seed()
    monkeypatch.setattr(api.deps, "get_store", lambda: s)
    monkeypatch.setattr(api.main, "get_store", lambda: s)
    api.deps._fake_llm.cache_clear()
    yield s
    api.deps._fake_llm.cache_clear()
    if request.param == "sql":
        s.close()


def _create(body):
    r = client.post("/enquiries", json=body)
    assert r.status_code == 200, r.text
    return r.json()["enquiry_id"]


def test_we_pay_freight_with_outbound_is_stored_and_costed(store):
    eid = _create({**BODY, "outbound_freight_per_piece": "2.50"})
    assert store.get_enquiry(eid).outbound_freight_per_piece == D("2.50")
    res = client.get(f"/enquiries/{eid}/result")
    assert res.status_code == 200, res.text


def test_outbound_freight_raises_worst_cost_by_exactly_that_amount(store):
    low = client.get(f"/enquiries/{_create({**BODY, 'outbound_freight_per_piece': '0'})}/result").json()
    high = client.get(f"/enquiries/{_create({**BODY, 'outbound_freight_per_piece': '2.50'})}/result").json()
    assert D(high["worst_cost"]) - D(low["worst_cost"]) == D("2.50")


def test_we_pay_freight_without_outbound_is_not_costed(store):
    eid = _create(BODY)
    assert store.get_enquiry(eid).outbound_freight_per_piece is None
    assert client.get(f"/enquiries/{eid}/result").status_code == 409  # engine: Missing, the owner is asked


@pytest.mark.parametrize("extra", [
    {"freight_payer": "buyer", "outbound_freight_per_piece": "2.50"},
    {"outbound_freight_per_piece": "-1"},
    {"outbound_freight_per_piece": "NaN"},
])
def test_invalid_outbound_freight_is_refused_and_nothing_stored(store, extra):
    before = len(store.list_enquiries())
    r = client.post("/enquiries", json={**BODY, **extra})
    assert r.status_code == 422, r.text
    assert len(store.list_enquiries()) == before
