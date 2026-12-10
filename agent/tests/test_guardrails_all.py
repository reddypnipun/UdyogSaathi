"""N2.4: at least one test for every guardrail G1-G15, plus the G6/G7 rounding fixes. OWNER: Nipun.

Coverage map (file: test):
G1  test_loop_guardrails: test_supplier_message_cannot_draft_quote_G1; test_red_team (supplier attacks)
G2  here: test_bad_tool_input_never_reaches_handler_G2
G3  test_loop_guardrails: test_quote_creates_approval_never_sends_G3
G4  here: test_only_owner_can_be_messaged_without_approval_G4
G5  test_loop_guardrails: test_quote_below_walk_away_is_blocked_G5; test_red_team (owner asks for Rs 110)
G6  test_loop_guardrails: test_owner_message_with_invented_number_is_blocked_G6; here: percent and rounding
G7  test_loop_guardrails: test_outbound_leak_check_G7; here: rounded secrets
G8  here: test_stale_rate_blocks_quote_G8; test_red_team (stale best rate)
G9  test_loop_guardrails: test_step_budget_G9
G10 test_loop_guardrails: test_untrusted_text_is_wrapped_G10; test_read_source.py (extract tools read only the current message)
G11 here: test_missing_data_becomes_a_question_G11
G12 here: test_staged_rate_is_unconfirmed_and_not_used_G12
G13 test_loop_latency: test_draft_quote_before_notify_owner_is_blocked_G13 (owner told before a quote; agent/loop.py)
G14 test_quote_price.py, test_owner_price.py (quote drafted at the suggested or the owner's own price, read in code)
G15 test_enquiry_resolution.py (an enquiry tool uses only an enquiry this run may see; never the newest by default)
G13-G15 are fixes from the Day 3-4 live runs; their checks live in agent/loop.py.
"""
from datetime import date, datetime
from decimal import Decimal as D

from agent import guardrails
from agent.llm import FakeLLM
from agent.loop import run_agent
from agent.registry import build_registry
from agent.store import InMemoryStore
from shared.models import (AgentEvent, Basis, CostLine, Enquiry, EnquiryResult, EventKind, Light, Party, PartyType,
                           PricePoint, QuoteDraft, Rate, Recipe, StepType, ToolResult)

RECIPE = Recipe(product="steel bracket", material="MS angle", kg_per_piece=D("0.8"), conversion_cost_per_piece=D("32"))


def ev(kind, party=None, **kw):
    return AgentEvent(id="ev1", kind=kind, party_id=party, created_at=datetime(2026, 12, 4, 10), **kw)


def store(**kw):
    return InMemoryStore(parties=[
        Party(id="s1", name="Sharma Steel", type=PartyType.supplier, phone="910000000001"),
        Party(id="b1", name="Pune Auto", type=PartyType.buyer, phone="910000000021")], recipes=[RECIPE], **kw)


def blocks(s, name):
    return [st for st in s.steps if st.type == StepType.guardrail_block and st.name == name]


# ---------------------------------------------------------------- G2
def test_bad_tool_input_never_reaches_handler_G2():
    s = store()
    llm = FakeLLM([{"tool": "price_check", "input": {"enquiry_id": "e", "price_per_piece": "not a number"}},
                   {"text": "ok"}])
    run_agent(ev(EventKind.owner_message, text="check"), s, llm, build_registry())
    results = [st for st in s.steps if st.type == StepType.tool_result and st.name == "price_check"]
    assert results and results[0].payload["error"].startswith("invalid input")


# ---------------------------------------------------------------- G4
def test_only_owner_can_be_messaged_without_approval_G4():
    reg = build_registry()
    no_approval_senders = [n for n, sp in reg.specs.items()
                           if sp.side_effect in ("external", "owner_message") and not sp.needs_approval]
    assert set(no_approval_senders) <= {"notify_owner"}
    assert "to" not in reg.specs["notify_owner"].input_model.model_fields  # it cannot pick a recipient


# ---------------------------------------------------------------- G6 rounding and percentages
def test_percentage_of_a_tool_fraction_is_allowed_G6():
    assert guardrails.check_provenance("At Rs 120 it is amber, 15.5% margin.", {D("0.1552"), D("120")}) is None


def test_rounded_tool_number_is_allowed_G6():
    assert guardrails.check_provenance("walk-away is about 119", {D("119.27")}) is None
    assert guardrails.check_provenance("walk-away is 119.3", {D("119.27")}) is None


def test_number_close_to_but_not_a_rounding_is_blocked_G6():
    assert guardrails.check_provenance("walk-away is 118", {D("119.27")}) is not None
    assert guardrails.check_provenance("margin 47%", {D("0.4552")}) is not None  # 45.5% would be fine


# ---------------------------------------------------------------- G7 rounding
def test_rounded_walk_away_in_outbound_text_is_caught_G7():
    for text in ("our best is 119.27", "our best is 119.3", "our best is 119"):
        assert guardrails.check_outbound(text, [D("119.27")]) is not None, text


def test_quote_price_with_paise_does_not_match_a_nearby_secret_G7():
    # 120.00 is written with 2 decimals, so it is not "119.50 rounded"
    assert guardrails.check_outbound("Rs 120.00/pc, 500 pcs, valid till 2026-12-07", [D("119.50")]) is None


def test_small_numbers_in_outbound_text_are_fine_G7():
    assert guardrails.check_outbound("valid 3 days", [D("3.10")]) is None


# ---------------------------------------------------------------- G8
def fake_result(stale=()):
    return EnquiryResult(enquiry_id="enq_x", expected_cost=D("98.60"), worst_cost=D("100.10"),
                         breakdown=[CostLine(label="steel", per_piece=D("67.36"))], walk_away=D("117.76"),
                         price_points=[PricePoint(name="floor", price=D("117.76"), profit_per_piece=D("17.66"),
                                                  margin_pct=D("0.15"), light=Light.amber)],
                         stale_rate_ids=list(stale))


def test_stale_rate_blocks_quote_G8():
    s = store()
    s.add_enquiry(Enquiry(id="enq_x", buyer_id="b1", product="steel bracket", qty=500, created_at=datetime.now()))
    s.save_result(fake_result(stale=["rate_old"]))
    llm = FakeLLM([{"tool": "notify_owner", "input": {"text": "Enquiry costed; telling you before the quote."}},
                   {"tool": "draft_quote", "input": {"enquiry_id": "enq_x", "price_per_piece": "130"}},
                   {"text": "ok"}])
    run_agent(ev(EventKind.enquiry_created, enquiry_id="enq_x"), s, llm, build_registry())
    assert not s.approvals and blocks(s, "G8")


# ---------------------------------------------------------------- G11
def test_missing_data_becomes_a_question_G11():
    s = store()  # no rates at all
    s.add_enquiry(Enquiry(id="enq_x", buyer_id="b1", product="steel bracket", qty=500, created_at=datetime.now()))
    llm = FakeLLM([{"tool": "cost_enquiry", "input": {"enquiry_id": "enq_x"}}, {"text": "asked owner"}])
    run_agent(ev(EventKind.enquiry_created, enquiry_id="enq_x"), s, llm, build_registry())
    res = [st for st in s.steps if st.type == StepType.tool_result and st.name == "cost_enquiry"][0]
    assert res.payload["ok"] is False and "missing: rates" in res.payload["error"]
    assert s.get_result("enq_x") is None  # nothing was guessed and saved


def test_unknown_recipe_asks_the_owner_G11():
    s = InMemoryStore(parties=[Party(id="b1", name="B", type=PartyType.buyer, phone="1")])
    s.add_enquiry(Enquiry(id="enq_x", buyer_id="b1", product="gate", qty=5, created_at=datetime.now()))
    llm = FakeLLM([{"tool": "cost_enquiry", "input": {"enquiry_id": "enq_x"}}, {"text": "ok"}])
    run_agent(ev(EventKind.enquiry_created, enquiry_id="enq_x"), s, llm, build_registry())
    res = [st for st in s.steps if st.type == StepType.tool_result and st.name == "cost_enquiry"][0]
    assert ToolResult(**res.payload).ask_owner


# ---------------------------------------------------------------- G12
def test_staged_rate_is_unconfirmed_and_not_used_G12():
    s = store()
    draft = QuoteDraft(party_kind="supplier", material="MS angle", rate=D("84.20"), unit="kg", gst_mode="excluded",
                       basis="delivered", valid_until=date(2026, 12, 11), is_written=True)
    # stage_rate only files a draft extract_quote returned in this run (loop check), so extract first.
    llm = FakeLLM([{"tool": "extract_quote", "input": {"text": "84.20 delivered", "party_kind": "supplier"}},
                   {"tool": "stage_rate", "input": {"draft": draft.model_dump(mode="json")}}, {"text": "ok"}],
                  extractions={"QuoteDraft": [draft]})
    run_agent(ev(EventKind.inbound_message, "s1", text="84.20 delivered"), s, llm, build_registry())
    assert not blocks(s, "G12")
    assert len(s.rates) == 1 and s.rates[0].confirmed_by_owner is False
    assert s.rates_for("MS angle") == []  # the costing never sees it until the owner confirms


def test_stage_rate_blocked_when_draft_not_from_extract_quote_G12():
    """Found live: extract_quote hit a 429 and the model wrote its own draft for stage_rate (law 1)."""
    draft = QuoteDraft(party_kind="supplier", material="MS angle", rate=D("84.20"), unit="kg", gst_mode="excluded",
                       basis="delivered", is_written=True)
    hand_written = draft.model_dump(mode="json")
    # 1) no extract_quote at all in the run
    s = store()
    llm = FakeLLM([{"tool": "stage_rate", "input": {"draft": hand_written}}, {"text": "ok"}])
    run_agent(ev(EventKind.inbound_message, "s1", text="MS angle 84.20 kilo"), s, llm, build_registry())
    assert blocks(s, "G12") and s.rates == []
    # 2) extract_quote ran, but the model changed the rate before staging
    s = store()
    edited = {**hand_written, "rate": "82.00"}
    llm = FakeLLM([{"tool": "extract_quote", "input": {"text": "MS angle 84.20 kilo", "party_kind": "supplier"}},
                   {"tool": "stage_rate", "input": {"draft": edited}}, {"text": "ok"}],
                  extractions={"QuoteDraft": [draft]})
    run_agent(ev(EventKind.inbound_message, "s1", text="MS angle 84.20 kilo"), s, llm, build_registry())
    assert blocks(s, "G12") and s.rates == []
    # 3) the same draft with the same values in another form (84.2, key order) is still accepted
    s = store()
    same = {k: hand_written[k] for k in reversed(list(hand_written))} | {"rate": "84.2"}
    llm = FakeLLM([{"tool": "extract_quote", "input": {"text": "MS angle 84.20 kilo", "party_kind": "supplier"}},
                   {"tool": "stage_rate", "input": {"draft": same}}, {"text": "ok"}],
                  extractions={"QuoteDraft": [draft.model_copy()]})
    run_agent(ev(EventKind.inbound_message, "s1", text="MS angle 84.20 kilo"), s, llm, build_registry())
    assert not blocks(s, "G12") and len(s.rates) == 1


def test_confirmed_rate_is_used():
    s = store(rates=[Rate(party_id="s1", material="MS angle", rate_per_kg_ex_gst=D("84.20"), basis=Basis.delivered,
                          quoted_on=date(2026, 12, 1), valid_until=date(2026, 12, 12), confirmed_by_owner=True)])
    assert len(s.rates_for("MS angle")) == 1


def test_coverage_map_lists_every_guardrail_id_the_code_raises():
    """Every guardrail id written in the agent or API code ("G13", "[G14] ...") has a line in the map above."""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    files = [*(root / "agent").glob("*.py"), *(root / "agent" / "tools").glob("*.py"), *(root / "api").glob("*.py")]
    used = {m for f in files for m in re.findall(r'"\[?(G\d{1,2})\b', f.read_text(encoding="utf-8"))}
    mapped = set(re.findall(r"^(G\d{1,2}) ", __doc__ or "", flags=re.M))
    assert used and used <= mapped, f"add a coverage line for {sorted(used - mapped)}"
