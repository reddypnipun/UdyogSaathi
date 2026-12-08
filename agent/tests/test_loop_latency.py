"""Loop fixes from the P3.4 live runs: G13 (owner told before a quote), the HTTP status in the trace,
the busy message when a rate is waiting, and the closing line written in code. Offline (FakeLLM). OWNER: Pallavi."""
from datetime import datetime
from decimal import Decimal as D

import pytest

from agent.llm import FakeLLM
from agent.loop import busy_message, check_owner_told, llm_error_summary, run_agent
from agent.registry import build_registry
from api.deps import _seeded_store
from agent.tools.read_tools import EnquiryRead
from shared.models import AgentEvent, EventKind, GstMode, QuoteDraft, StepType


@pytest.fixture(autouse=True)
def unit_name(monkeypatch):
    monkeypatch.setenv("UNIT_NAME", "Shree Ganesh Fabricators")  # T3.2: a quote needs the configured business name


NOW = datetime(2026, 12, 8, 10, 0)
BUYER_MSG = "500 MS brackets chahiye, Pune ke liye apna truck bhejenge, 10 din mein. 120 rupaye piece?"


class LazyLLM(FakeLLM):
    """FakeLLM whose tool inputs may be callables, filled in when the turn is played."""

    def chat(self, system, messages, tools):
        if self.script and isinstance(self.script[0], dict) and "input" in self.script[0]:
            self.script[0]["input"] = {k: (v() if callable(v) else v) for k, v in self.script[0]["input"].items()}
        return super().chat(system, messages, tools)


class ServerError(Exception):
    """Shaped like google.genai.errors.ServerError: the HTTP status is on .code."""

    def __init__(self, code):
        super().__init__(f"{code} DEADLINE_EXCEEDED. secret request text")
        self.code = code


class FailAfter(LazyLLM):
    """Plays the script, then the next chat call fails like Gemini did live."""

    def __init__(self, script, code=503, **kw):
        super().__init__(script, **kw)
        self.code = code

    def chat(self, system, messages, tools):
        if not self.script:
            self.calls.append({"messages": messages, "tools": []})
            raise ServerError(self.code)
        return super().chat(system, messages, tools)


def buyer_run(script):
    s = _seeded_store()
    draft = EnquiryRead(product="MS brackets", qty=500, place="Pune", freight_payer="buyer", buyer_price=D("120"))
    enq = lambda: next(iter(s.enquiries))  # noqa: E731
    head = [{"tool": "extract_enquiry", "input": {"text": BUYER_MSG}},
            {"tool": "create_enquiry", "input": {"product": "MS brackets", "qty": 500, "place": "Pune",
                                                 "freight_payer": "buyer", "buyer_price": "120"}},
            {"tool": "cost_enquiry", "input": {"enquiry_id": enq}}]
    llm = LazyLLM(head + script(enq), extractions={"EnquiryRead": [draft]})
    ev = AgentEvent(id="ev_b", kind=EventKind.inbound_message, party_id="b_auto", text=BUYER_MSG, created_at=NOW)
    return s, llm, run_agent(ev, s, llm, build_registry())


def test_draft_quote_before_notify_owner_is_blocked_G13():
    s, llm, run = buyer_run(lambda enq: [
        {"tool": "draft_quote", "input": {"enquiry_id": enq, "price_per_piece": "120"}},  # skips the owner
        {"text": "drafted"}])
    assert any(st.type == StepType.guardrail_block and st.name == "G13" for st in s.steps)
    assert not s.approvals and run.status == "done"


def test_draft_quote_after_notify_owner_goes_to_approval_G13():
    s, llm, run = buyer_run(lambda enq: [
        {"tool": "draft_quote", "input": {"enquiry_id": enq, "price_per_piece": "120"}},  # blocked, model retries
        {"tool": "notify_owner", "input": {"text": "Rs 120 is GREEN, suggested Rs 124.20."}},
        {"tool": "draft_quote", "input": {"enquiry_id": enq, "price_per_piece": "120"}}])
    assert [st.name for st in s.steps if st.type == StepType.guardrail_block] == ["G13"]
    (a,) = s.approvals.values()
    assert run.status == "waiting_approval" and a.to_party_id == "b_auto"


def test_check_owner_told_only_gates_draft_quote():
    assert check_owner_told("draft_quote", False).guardrail == "G13"
    assert check_owner_told("draft_quote", True) is None
    assert check_owner_told("notify_owner", False) is None


def test_run_closes_in_code_after_approval_without_another_gemini_turn():
    s, llm, run = buyer_run(lambda enq: [
        {"tool": "notify_owner", "input": {"text": "Rs 120 is GREEN, suggested Rs 124.20."}},
        {"tool": "draft_quote", "input": {"enquiry_id": enq, "price_per_piece": "120"}},
        {"text": "this turn must never be played"}])
    (a,) = s.approvals.values()
    assert run.status == "waiting_approval" and run.ended_at is not None
    assert run.final_text == f"Waiting for your approval: quote to Pune Auto Components ({a.id})."
    assert len(llm.calls) == 5 and llm.script == [{"text": "this turn must never be played"}]
    assert [st.type for st in s.steps if st.run_id == run.id][-1] == StepType.final


def test_llm_error_step_records_http_status_not_message():
    assert llm_error_summary(ServerError(504)) == "LLM call failed: ServerError 504"
    assert llm_error_summary(RuntimeError("429 RESOURCE_EXHAUSTED")) == "LLM call failed: RuntimeError"


def test_gemini_failure_after_stage_rate_tells_owner_a_rate_is_waiting():
    s = _seeded_store()
    msg = "SS 304 sheet 198500 per ton plus GST delivered"
    draft = QuoteDraft(party_kind="supplier", material="SS sheet", grade="304", rate=D("198500"), unit="tonne",
                       gst_mode=GstMode.excluded, basis="delivered")
    extracted = lambda: next(st.payload["data"] for st in s.steps  # noqa: E731
                             if st.type == StepType.tool_result and st.name == "extract_quote")
    llm = FailAfter([{"tool": "extract_quote", "input": {"text": msg, "party_kind": "supplier"}},
                     {"tool": "stage_rate", "input": {"draft": extracted}}],
                    code=503, extractions={"QuoteDraft": [draft]})
    run = run_agent(AgentEvent(id="ev_v", kind=EventKind.inbound_message, party_id="s_sharma", text=msg,
                               created_at=NOW), s, llm, build_registry())
    (rate,) = [r for r in s.rates if r.party_id == "s_sharma" and not r.confirmed_by_owner]
    assert run.status == "error"
    assert any(st.type == StepType.error and st.summary == "LLM call failed: ServerError 503" for st in s.steps)
    (msg_out,) = s.owner_outbox
    assert "AI service busy" in msg_out and "waiting for your confirmation" in msg_out and rate.id in msg_out
    assert "secret request text" not in msg_out


def test_busy_message_without_a_staged_rate_is_unchanged():
    assert busy_message([]) == ("I could not process the last message (AI service busy). "
                                "Please look at it on the dashboard.")
