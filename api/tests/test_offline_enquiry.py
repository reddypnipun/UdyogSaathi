"""USE_FAKE_LLM=1 (offline dashboard): a new enquiry is costed by the engine with no AI model.
Added by Nipun's Claude on 2026-12-08 (blocker in docs/progress/Priyanshu.md and Nipun.md); OWNER of deps.py: Tarang."""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

import api.deps
import api.main
from agent.llm import FakeLLM
from shared.models import StepType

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
    assert run.final_text == "Costed offline (no AI model): open the costing on the dashboard."
    assert store.get_result(eid) is not None
    assert [st.name for st in store.steps_for(run.id) if st.type == StepType.tool_call] == ["cost_enquiry"]


def test_other_events_still_end_at_once(store):
    r = client.post("/simulate/message", json={"from_phone": "910000000001", "text": "MS angle 83.10 delivered"})
    assert r.status_code == 200, r.text
    assert len(store.list_enquiries()) == len(api.deps._seeded_store().list_enquiries())
    run = next(x for x in store.list_runs() if x.id == r.json()["run_id"])
    assert run.final_text == "done"
    assert [st for st in store.steps_for(run.id) if st.type == StepType.tool_call] == []


def test_failed_costing_reports_failure_without_result_or_outbound(store):
    from api import whatsapp

    before = len(whatsapp.transport_log())
    r = client.post("/enquiries", json={**ENQ_BODY, "product": "unsupported widget"})
    assert r.status_code == 200, r.text
    eid = r.json()["enquiry_id"]
    run = next(x for x in store.list_runs() if x.id == r.json()["run_id"])
    assert run.status == "done"
    assert "could not be completed" in run.final_text
    assert "Costed offline" not in run.final_text
    assert store.get_result(eid) is None
    assert client.get(f"/enquiries/{eid}/result").status_code == 409
    assert [st.name for st in store.steps_for(run.id) if st.type == StepType.tool_call] == ["cost_enquiry"]
    assert store.list_approvals() == []
    assert len(whatsapp.transport_log()) == before


@pytest.mark.parametrize("products", [
    ("steel bracket", "unsupported widget"),
    ("unsupported widget", "steel bracket"),
])
def test_independent_offline_runs_do_not_share_costing_outcome(store, products):
    from api import whatsapp

    before = len(whatsapp.transport_log())
    for product in products:
        r = client.post("/enquiries", json={**ENQ_BODY, "product": product})
        assert r.status_code == 200, r.text
        eid = r.json()["enquiry_id"]
        run = next(x for x in store.list_runs() if x.id == r.json()["run_id"])
        assert [st.name for st in store.steps_for(run.id) if st.type == StepType.tool_call] == ["cost_enquiry"]
        if product == "steel bracket":
            assert run.final_text.startswith("Costed offline")
            assert store.get_result(eid) is not None
        else:
            assert "could not be completed" in run.final_text
            assert store.get_result(eid) is None
    assert store.list_approvals() == []
    assert len(whatsapp.transport_log()) == before


@pytest.mark.parametrize("reply", [
    [],
    [{"type": "tool_result", "tool_use_id": "toolu_offline_cost", "content": "not json", "is_error": False}],
    [{"type": "tool_result", "tool_use_id": "other", "content": '{"ok": true, "data": {"enquiry_id": "enq_1"}}', "is_error": False}],
    [{"type": "tool_result", "tool_use_id": "toolu_offline_cost", "content": '{"ok": true, "data": {"enquiry_id": "other"}}', "is_error": False}],
    [{"type": "tool_result", "tool_use_id": "toolu_offline_cost", "content": '{"ok": true, "data": {"enquiry_id": "enq_1"}}', "is_error": True}],
])
def test_missing_malformed_or_unrelated_result_cannot_claim_success(reply):
    llm = api.deps._offline_llm_class()()
    first = {"role": "user", "content": "EVENT: enquiry_created\nENQUIRY ID: enq_1"}
    call = {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_offline_cost",
                                             "name": "cost_enquiry", "input": {"enquiry_id": "enq_1"}}]}
    turn = llm.chat("", [first, call, {"role": "user", "content": reply}], [])
    assert turn.stop_reason == "end_turn"
    assert "could not be completed" in turn.text


def test_unrelated_tool_call_cannot_claim_costing_success():
    llm = api.deps._offline_llm_class()()
    messages = [
        {"role": "user", "content": "EVENT: enquiry_created\nENQUIRY ID: enq_1"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_offline_cost",
                                           "name": "price_check", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_offline_cost",
                                     "content": json.dumps({"ok": True, "data": {"enquiry_id": "enq_1"}}),
                                     "is_error": False}]},
    ]
    assert "could not be completed" in llm.chat("", messages, []).text


def test_wrong_enquiry_call_or_malformed_message_cannot_claim_success():
    llm = api.deps._offline_llm_class()()
    first = {"role": "user", "content": "EVENT: enquiry_created\nENQUIRY ID: enq_1"}
    result = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_offline_cost",
                                          "content": json.dumps({"ok": True, "data": {"enquiry_id": "enq_1"}}),
                                          "is_error": False}]}
    wrong_call = {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_offline_cost",
                                                  "name": "cost_enquiry", "input": {"enquiry_id": "other"}}]}
    assert "could not be completed" in llm.chat("", [first, wrong_call, result], []).text
    assert "could not be completed" in llm.chat("", [first, None, result], []).text
