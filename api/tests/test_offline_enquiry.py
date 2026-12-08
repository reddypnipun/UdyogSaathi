"""USE_FAKE_LLM=1 (offline dashboard): a new enquiry is costed by the engine with no AI model.
Added by Nipun's Claude on 2026-12-08 (blocker in docs/progress/Priyanshu.md and Nipun.md); OWNER of deps.py: Tarang."""
from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

import api.deps
import api.main
from agent.llm import FakeLLM

client = TestClient(api.main.app)
ENQ_BODY = {"buyer_id": "b_auto", "product": "steel bracket", "qty": 500, "place": "Pune", "freight_payer": "buyer",
            "buyer_price": "120"}


@pytest.fixture(params=["memory", "sql"])
def store(request, tmp_path, monkeypatch):
    for k, v in {"WHATSAPP_DRY_RUN": "1", "USE_FAKE_LLM": "1", "SIMULATE_ENABLED": "1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    def no_network(self, req):
        raise AssertionError(f"real network call attempted to {req.url.host}")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    if request.param == "memory":
        s = api.deps._seeded_store()
    else:
        from api.store_sql import SqlStore
        s = SqlStore(f"sqlite:///{(tmp_path / 'offline.db').as_posix()}", owner_phone="910000000099")
        s.seed()
    monkeypatch.setattr(api.deps, "get_store", lambda: s)
    monkeypatch.setattr(api.main, "get_store", lambda: s)
    api.deps._fake_llm.cache_clear()
    yield s
    api.deps._fake_llm.cache_clear()
    if request.param == "sql":
        s.close()


def test_offline_llm_is_still_a_fake_llm(store):
    assert isinstance(api.deps.get_llm(), FakeLLM)


def test_a_dashboard_enquiry_is_costed_offline(store):
    approvals_before = len(store.list_approvals())
    r = client.post("/enquiries", json=ENQ_BODY)
    assert r.status_code == 200, r.text
    eid = r.json()["enquiry_id"]
    res = client.get(f"/enquiries/{eid}/result")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["enquiry_id"] == eid and body["light_at_buyer_price"] in ("green", "amber", "red") and body["worst_cost"]
    # it only costs: nothing drafted, nothing waiting for approval
    assert len(store.list_approvals()) == approvals_before
    run = next(x for x in store.list_runs() if x.id == r.json()["run_id"])
    assert run.status == "done"


def test_other_events_still_end_at_once(store):
    r = client.post("/simulate/message", json={"from_phone": "910000000001", "text": "MS angle 83.10 delivered"})
    assert r.status_code == 200, r.text
    assert len(store.list_enquiries()) == len(api.deps._seeded_store().list_enquiries())
