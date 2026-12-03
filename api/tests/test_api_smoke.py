"""Smoke tests for the API with the fake LLM. OWNER: Tarang. Run: pytest api -q"""
import os

os.environ["USE_FAKE_LLM"] = "1"
os.environ["WHATSAPP_DRY_RUN"] = "1"

from fastapi.testclient import TestClient  # noqa: E402

from api.main import app  # noqa: E402

c = TestClient(app)


def test_health():
    assert c.get("/health").json()["ok"]


def test_rates_seeded():
    assert len(c.get("/rates").json()) >= 3


def test_webhook_verify_rejects_wrong_token():
    assert c.get("/webhook/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "nope"}).status_code == 403


def test_simulate_message_runs_agent():
    r = c.post("/simulate/message", json={"from_phone": "910000000001", "text": "MS angle 84 kilo GST alag delivered"})
    assert r.status_code == 200 and r.json()["run_id"]
    assert c.get(f"/runs/{r.json()['run_id']}/steps").json()
