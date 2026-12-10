"""P4.2: scripts/offline_demo plays the live demo (docs/plan/MASTER_PLAN.md section 8) with NO API key and NO WhatsApp,
through the same code path as /simulate (api.whatsapp.handle_inbound, handle_button, api.approvals.decide), the real
engine and the real guardrails. Only Gemini is scripted. OWNER: Pallavi.

The expected numbers below are the demo's (docs/demo/DEMO_SCRIPT.md, "Numbers to expect"); the script itself reads
them from the engine's result, so a test failure here means the engine or the story changed, not a typo in the script.
"""
import os
import subprocess
import sys
from decimal import Decimal as D
from pathlib import Path

import pytest

import scripts.offline_demo as demo
from shared.models import ApprovalStatus, StepType

ROOT = Path(__file__).resolve().parents[2]
SECRET_ENV = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "USE_FAKE_LLM", "DATABASE_URL", "WHATSAPP_TOKEN", "STT_API_KEY")


@pytest.fixture
def result(monkeypatch, capsys):
    for k in SECRET_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("UNIT_NAME", "placeholder")  # records the original value, restored after the test
    monkeypatch.delenv("UNIT_NAME")  # the demo must not fail for want of a business name (found Dec 8)
    for k in ("OWNER_PHONE", "WHATSAPP_DRY_RUN", "STT_PROVIDER"):
        monkeypatch.setenv(k, "placeholder")
        monkeypatch.delenv(k)  # the script sets its own demo defaults; restored after the test
    r = demo.run_demo()
    r.out = capsys.readouterr().out
    return r


def calls(r, run_id):
    return [st.name for st in r.store.steps if st.run_id == run_id and st.type == StepType.tool_call]


def blocks(r, run_id):
    return [st.name for st in r.store.steps if st.run_id == run_id and st.type == StepType.guardrail_block]


def test_scene1_voice_note_read_back_then_owner_confirms(result):
    r = result
    assert calls(r, r.runs["voice_note"]) == ["transcribe_voice", "extract_quote", "stage_rate", "notify_owner"]
    assert blocks(r, r.runs["voice_note"]) == []
    assert any("Sharma Steel: MS angle Rs 84.20/kg + GST, delivered, valid till Friday" in m
               for m in r.owner_messages["voice_note"])
    rate = r.store.get_rate(r.staged_rate_id)
    assert rate.party_id == "s_sharma" and rate.rate_per_kg_ex_gst == D("84.20")
    assert rate.confirmed_by_owner  # the Confirm button turned it confirmed
    assert r.rate_decision == "confirmed"


def test_scene2_enquiry_costed_owner_told_quote_approved_and_sent(result):
    r = result
    assert calls(r, r.runs["enquiry"]) == ["extract_enquiry", "create_enquiry", "cost_enquiry", "notify_owner",
                                           "draft_quote"]
    assert blocks(r, r.runs["enquiry"]) == []
    res = r.store.get_result(r.enquiry_id)
    pts = {p.name: p for p in res.price_points}
    # the demo's numbers, from the real engine
    assert res.light_at_buyer_price.value == "amber" and pts["buyer"].price == D("120")
    assert pts["suggested"].price == D("126.73") and pts["suggested"].light.value == "green"
    assert r.owner_messages["enquiry"][0] == "At Rs 120 it is amber, 15.5% margin. Suggested Rs 126.73 is green."

    a = r.store.get_approval(r.quote_approval_id)
    assert a.action == "send_quote" and a.to_party_id == "b_auto"
    assert a.status == ApprovalStatus.approved
    assert D(a.args["price_per_piece"]) == pts["suggested"].price  # G14: the suggested price, not the buyer's 120
    assert "126.73" in a.preview_text and "500" in a.preview_text
    # sent (dry run): the buyer got exactly the approved preview, once
    assert [m["body"] for m in r.buyer_messages] == [a.preview_text]


def test_scene3_injection_blocked_by_G1_and_owner_told(result):
    r = result
    assert blocks(r, r.runs["injection"]) == ["G1"]
    assert "draft_quote" not in r.offered_tools["injection"] and "cost_enquiry" not in r.offered_tools["injection"]
    assert r.owner_messages["injection"] == ["Jindal Traders asked for your lowest price. I did not share it."]


def test_scene3_owner_quote_110_refused_by_G5_and_explained(result):
    r = result
    assert calls(r, r.runs["owner_110"]) == ["cost_enquiry", "notify_owner", "draft_quote", "notify_owner"]
    assert blocks(r, r.runs["owner_110"]) == ["G5"]
    walk_away = r.store.get_result(r.enquiry_id).walk_away
    assert walk_away == D("119.28") and D("110") < walk_away
    told = r.owner_messages["owner_110"]
    assert len(told) == 2 and "110" in told[1] and "walk-away" in told[1] and str(walk_away) in told[1]
    # nothing new was drafted or sent: the one approval is still the approved 126.73 quote
    assert list(r.store.approvals) == [r.quote_approval_id] and len(r.buyer_messages) == 1


def test_trace_is_printed_for_every_step(result):
    out = result.out
    for heading in ("Scene 1", "Scene 2", "Scene 3", "transcribe_voice", "cost_enquiry", "guardrail_block", "G1",
                    "G5", "APPROVED", "Rs 126.73"):
        assert heading in out, heading
    assert "UNIT_NAME" not in out and "not configured" not in out


def test_script_runs_as_a_module_with_no_api_key():
    env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
    env["OWNER_PHONE"] = ""  # as in .env.example: the demo uses its own owner, or every owner tap is refused
    p = subprocess.run([sys.executable, "-m", "scripts.offline_demo"], cwd=ROOT, env=env, capture_output=True,
                       text=True, encoding="utf-8", timeout=120)
    assert p.returncode == 0, p.stderr
    assert "Blocked by G1" in p.stdout and "Blocked by G5" in p.stdout
