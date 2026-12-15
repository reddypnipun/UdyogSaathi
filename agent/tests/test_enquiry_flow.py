"""P3.2 buyer enquiry flow + stage_rate refusal in the final message. Runs with NO API key (FakeLLM).
OWNER: Pallavi."""
from datetime import datetime
from decimal import Decimal as D

import pytest

from agent.llm import FakeLLM
from agent.loop import final_text, run_agent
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
    """FakeLLM whose tool inputs may be callables, filled in when the turn is played (ids and drafts the run
    created earlier: the seeded store's id counter makes them unknown up front)."""

    def chat(self, system, messages, tools):
        if self.script and isinstance(self.script[0], dict) and "input" in self.script[0]:
            self.script[0]["input"] = {k: (v() if callable(v) else v) for k, v in self.script[0]["input"].items()}
        return super().chat(system, messages, tools)


def buyer_event(text=BUYER_MSG):
    return AgentEvent(id="ev_buyer", kind=EventKind.inbound_message, party_id="b_auto", text=text, created_at=NOW)


def test_buyer_enquiry_flow_ends_in_approval_and_sends_nothing(monkeypatch):
    from api import whatsapp
    sent = []
    monkeypatch.setattr(whatsapp, "send_text", lambda to, body: sent.append((to, body)))
    s = _seeded_store()
    draft = EnquiryRead(product="MS brackets", qty=500, place="Pune", freight_payer="buyer", buyer_price=D("120"))
    enq = lambda: next(iter(s.enquiries))  # noqa: E731 - the enquiry create_enquiry made in this run
    llm = LazyLLM([
        {"tool": "extract_enquiry", "input": {"text": BUYER_MSG}},
        {"tool": "create_enquiry", "input": {"product": "MS brackets", "qty": 500, "place": "Pune",
                                             "freight_payer": "buyer", "buyer_price": "120"}},
        {"tool": "cost_enquiry", "input": {"enquiry_id": enq}},
        {"tool": "notify_owner", "input": {"text": "Pune Auto: 500 brackets at Rs 120 is GREEN. "
                                                   "Suggested Rs 124.20. Drafting quote at 120."}},
        {"tool": "draft_quote", "input": {"enquiry_id": enq, "price_per_piece": "120"}},
    ], extractions={"EnquiryRead": [draft]})
    run = run_agent(buyer_event(), s, llm, build_registry())

    steps = [st for st in s.steps if st.run_id == run.id]
    calls = [st.name for st in steps if st.type == StepType.tool_call]
    assert calls == ["extract_enquiry", "create_enquiry", "cost_enquiry", "notify_owner", "draft_quote"]
    assert not any(st.type == StepType.guardrail_block for st in steps)
    assert run.status == "waiting_approval"
    (a,) = s.approvals.values()
    assert a.status.value == "pending" and a.to_party_id == "b_auto" and a.action == "send_quote"
    assert a.args["price_per_piece"] == str(next(p.price for p in s.get_result(enq()).price_points
                                                 if p.name == "suggested"))  # not the buyer's 120 (G14)
    assert len(s.owner_outbox) == 1 and "GREEN" in s.owner_outbox[0]
    assert sent == []  # nothing went to the buyer: only the owner's approval sends it
    # closing line written in code, no Gemini turn after draft_quote
    assert len(llm.calls) == 5
    assert run.final_text == f"Waiting for your approval: quote to Pune Auto Components ({a.id})."


def test_stage_rate_missing_fields_final_says_not_saved():
    s = _seeded_store()
    msg = "MS angle 84 rupaye kilo"  # no GST, no basis
    draft = QuoteDraft(party_kind="supplier", material="MS angle", rate=D("84"), unit="kg", gst_mode=GstMode.unknown)
    # stage_rate gets exactly what extract_quote returned (else G12 blocks it), read from the trace
    extracted = lambda: next(st.payload["data"] for st in s.steps  # noqa: E731
                             if st.type == StepType.tool_result and st.name == "extract_quote")
    llm = LazyLLM([
        {"tool": "extract_quote", "input": {"text": msg, "party_kind": "supplier"}},
        {"tool": "stage_rate", "input": {"draft": extracted}},
        {"text": "Filed Sharma's MS angle rate."},  # the model claims success
    ], extractions={"QuoteDraft": [draft]})
    run = run_agent(AgentEvent(id="ev_s", kind=EventKind.inbound_message, party_id="s_sharma", text=msg,
                               created_at=NOW), s, llm, build_registry())
    assert run.final_text.startswith("Rate NOT saved: missing:")
    assert "Filed Sharma's MS angle rate." in run.final_text
    assert not [r for r in s.rates if r.party_id == "s_sharma" and not r.confirmed_by_owner]


def test_stage_rate_blocked_by_G12_final_says_not_saved():
    s = _seeded_store()
    draft = {"party_kind": "supplier", "material": "MS angle", "rate": "84", "unit": "kg",
             "gst_mode": "extra", "gst_pct": "18", "basis": "delivered"}
    llm = FakeLLM([{"tool": "stage_rate", "input": {"draft": draft}}, {"text": "Rate filed."}])
    run = run_agent(AgentEvent(id="ev_g", kind=EventKind.inbound_message, party_id="s_sharma",
                               text="MS angle 84 kilo", created_at=NOW), s, llm, build_registry())
    assert any(st.type == StepType.guardrail_block and st.name == "G12" for st in s.steps)
    assert run.final_text.startswith("Rate NOT saved: [G12]")


def test_final_text_unchanged_when_a_rate_was_staged_or_none_refused():
    assert final_text("done", [], False) == "done"
    assert final_text("done", ["missing: basis"], True) == "done"
    assert final_text("", ["missing: basis"], False) == "Rate NOT saved: missing: basis."


# ---------------------------------------------------------------- create_enquiry gets what extract_enquiry read
def test_create_enquiry_fills_buyer_price_the_model_left_out():
    """Found live: extract_enquiry read buyer_price 120, create_enquiry was called without it."""
    s = _seeded_store()
    draft = EnquiryRead(product="MS brackets", qty=500, place="Pune", freight_payer="buyer", buyer_price=D("120"))
    llm = LazyLLM([
        {"tool": "extract_enquiry", "input": {"text": BUYER_MSG}},
        {"tool": "create_enquiry", "input": {"product": "MS brackets", "qty": 500, "place": "Pune",
                                             "freight_payer": "buyer", "spec": None}},  # no buyer_price
        {"tool": "cost_enquiry", "input": {"enquiry_id": lambda: next(iter(s.enquiries))}},
        {"text": "costed"}], extractions={"EnquiryRead": [draft]})
    run = run_agent(buyer_event(), s, llm, build_registry())
    (e,) = s.enquiries.values()
    assert e.buyer_price == D("120") and e.spec is None
    assert s.get_result(e.id).light_at_buyer_price is not None  # costed at the buyer's price
    (call,) = [st for st in s.steps if st.run_id == run.id and st.name == "create_enquiry"
               and st.type == StepType.tool_call]
    assert call.payload["filled_from_extract_enquiry"] == ["buyer_price"]


def test_fill_keeps_model_values_and_needs_an_extract_in_this_run():
    from agent.loop import fill_enquiry_args
    draft = {"product": "MS brackets", "qty": 500, "place": "Pune", "freight_payer": "buyer",
             "buyer_price": "120", "spec": None, "deadline": None, "missing_fields": []}
    args = {"product": "MS bracket", "qty": 400, "place": "Pune"}
    out, filled = fill_enquiry_args("create_enquiry", args, [draft])
    assert out == {**args, "freight_payer": "buyer", "buyer_price": "120"} and filled == ["buyer_price", "freight_payer"]
    assert "spec" not in out  # the draft had no spec either: nothing invented
    assert fill_enquiry_args("create_enquiry", args, []) == (args, [])  # e.g. an owner message, no extract
    assert fill_enquiry_args("cost_enquiry", {"enquiry_id": "x"}, [draft]) == ({"enquiry_id": "x"}, [])


def test_owner_instruction_stage_rate_with_named_party_stages_for_that_supplier():
    """Parity fix: an owner instruction quoting a supplier's rate has no sender party on the event; stage_rate
    must file it for the party_id the model passes (found in the party book), never crash on party=None and
    never invent a supplier."""
    s = _seeded_store()
    msg = "Sharma Steel ka MS angle 84 rupaye kilo, GST excluded, delivered. File it."
    draft = QuoteDraft(party_kind="supplier", material="MS angle", rate=D("84"), unit="kg",
                       gst_mode=GstMode.excluded, basis="delivered", valid_until=None, is_written=True)
    extracted = lambda: next(st.payload["data"] for st in s.steps  # noqa: E731
                             if st.type == StepType.tool_result and st.name == "extract_quote")
    llm = LazyLLM([
        {"tool": "extract_quote", "input": {"text": msg, "party_kind": "supplier"}},
        {"tool": "stage_rate", "input": {"draft": extracted, "party_id": "s_sharma"}},
        {"text": "Filed."},
    ], extractions={"QuoteDraft": [draft]})
    run = run_agent(AgentEvent(id="ev_owner", kind=EventKind.owner_message, text=msg, created_at=NOW),
                    s, llm, build_registry())
    staged = [r for r in s.rates if r.party_id == "s_sharma" and not r.confirmed_by_owner]
    assert staged, "rate must be staged for Sharma when the owner names the party"
    assert run.status != "error"


def test_owner_instruction_stage_rate_without_party_refuses_cleanly():
    s = _seeded_store()
    msg = "MS angle 84 rupaye kilo file kar do"
    draft = QuoteDraft(party_kind="supplier", material="MS angle", rate=D("84"), unit="kg",
                       gst_mode=GstMode.excluded, basis="delivered", is_written=True)
    extracted = lambda: next(st.payload["data"] for st in s.steps  # noqa: E731
                             if st.type == StepType.tool_result and st.name == "extract_quote")
    llm = LazyLLM([
        {"tool": "extract_quote", "input": {"text": msg, "party_kind": "supplier"}},
        {"tool": "stage_rate", "input": {"draft": extracted}},
        {"text": "Could not file."},
    ], extractions={"QuoteDraft": [draft]})
    run = run_agent(AgentEvent(id="ev_owner2", kind=EventKind.owner_message, text=msg, created_at=NOW),
                    s, llm, build_registry())
    assert run.status != "error"  # a clean tool refusal, not a crash
    assert not [r for r in s.rates if r.material == "MS angle" and r.rate_per_kg_ex_gst == D("84")]
