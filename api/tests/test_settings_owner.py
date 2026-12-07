"""Owner identity: PUT /settings cannot change owner_phone; Settings responses mask it. OWNER: Tarang.
Run: pytest -q api/tests/test_settings_owner.py

The full number stays internal (owner-only buttons, owner notifications). Not authentication: the API is local-only.
"""
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

import api.deps
import api.main
from api import whatsapp
from shared.models import ApprovalRequest, ApprovalStatus

OWNER = "910000000099"  # fake demo numbers
ATTACKER = "919999999999"
SUPPLIER = "910000000001"
c = TestClient(api.main.app)


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("WHATSAPP_DRY_RUN", "1")
    monkeypatch.setenv("USE_FAKE_LLM", "1")
    monkeypatch.setenv("OWNER_PHONE", OWNER)

    def no_network(self, request):
        raise AssertionError("real network call attempted")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    whatsapp._clear_transport_log()
    yield
    whatsapp._clear_transport_log()


@pytest.fixture
def store(monkeypatch):
    s = api.deps._seeded_store()
    monkeypatch.setattr(api.deps, "get_store", lambda: s)
    monkeypatch.setattr(api.main, "get_store", lambda: s)
    return s


def test_get_settings_masks_the_owner_phone(store):
    r = c.get("/settings")
    assert r.status_code == 200 and r.json()["owner_phone"] == "******0099" and OWNER not in r.text


def test_no_owner_configured_stays_empty(monkeypatch, store):
    store._settings = store.settings().model_copy(update={"owner_phone": ""})
    assert c.get("/settings").json()["owner_phone"] == ""


@pytest.mark.parametrize("sent", [ATTACKER, "", "******0099", "+" + ATTACKER, "0"])
def test_put_cannot_change_the_owner_phone(store, sent):
    body = c.get("/settings").json() | {"owner_phone": sent}
    r = c.put("/settings", json=body)
    assert r.status_code == 200 and r.json()["owner_phone"] == "******0099"
    assert store.settings().owner_phone == OWNER
    assert ATTACKER not in r.text and OWNER not in r.text


def test_masked_round_trip_keeps_the_number_and_changes_the_rest(store):
    body = c.get("/settings").json()
    body["target_pct"], body["stretch_pct"] = "0.22", "0.27"
    r = c.put("/settings", json=body)
    assert r.status_code == 200 and r.json() == c.get("/settings").json()
    s = store.settings()
    assert str(s.target_pct) == "0.22" and str(s.stretch_pct) == "0.27" and s.owner_phone == OWNER


def test_put_without_owner_phone_still_works(store):
    body = {k: v for k, v in c.get("/settings").json().items() if k != "owner_phone"} | {"floor_pct": "0.16"}
    assert c.put("/settings", json=body).status_code == 200
    assert str(store.settings().floor_pct) == "0.16" and store.settings().owner_phone == OWNER


def test_bad_values_are_still_422_and_change_nothing(store):
    before = store.settings()
    body = c.get("/settings").json() | {"floor_pct": "0.9", "owner_phone": ATTACKER}
    assert c.put("/settings", json=body).status_code == 422
    assert store.settings() == before


def test_after_an_overwrite_attempt_owner_checks_and_messages_use_the_real_number(monkeypatch, store):
    c.put("/settings", json=c.get("/settings").json() | {"owner_phone": ATTACKER})
    monkeypatch.setattr(api.deps, "process_event", lambda ev: None)
    import os
    from agent.templates import render  # T3.4: a real fixed-template request (decision-time checks)
    a = ApprovalRequest(id=store.new_id("appr"), run_id="run_x", action="request_rates",
                        args={"material": "MS angle", "qty_hint": None},
                        preview_text=render("request_rates_no_qty", party_name="Sharma Steel", material="MS angle",
                                            unit_name=os.environ["UNIT_NAME"]),
                        to_party_id="s_sharma", created_at=datetime(2026, 12, 6, 10))
    store.add_approval(a)
    whatsapp.handle_button(ATTACKER, f"approve:{a.id}")
    assert store.approvals[a.id].status == ApprovalStatus.pending  # the attacker is not the owner
    whatsapp.handle_button(OWNER, f"approve:{a.id}")
    assert store.approvals[a.id].status == ApprovalStatus.approved
    (e,) = whatsapp.deliver_run_notifications(store, ["hello owner"], [], [])
    assert e["to"] == "******0099"
