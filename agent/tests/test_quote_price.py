"""G14: draft_quote is at the engine's suggested price unless the owner named another one; the owner's price still
passes the floor check (G5). Runs with NO API key (FakeLLM). OWNER: Pallavi.
Found live: the agent drafted at 120 (the buyer's price) instead of the suggested 126.73."""
from datetime import datetime
from decimal import Decimal as D

import pytest

from agent.loop import owner_prices, run_agent, set_quote_price
from agent.registry import build_registry
from agent.tests.test_enquiry_flow import BUYER_MSG, LazyLLM, buyer_event
from agent.tools.read_tools import EnquiryRead
from api.deps import _seeded_store
from engine import cost_enquiry
from shared.models import AgentEvent, Enquiry, EventKind, StepType

NOW = datetime(2026, 12, 8, 10, 0)


@pytest.fixture(autouse=True)
def unit_name(monkeypatch):
    monkeypatch.setenv("UNIT_NAME", "Shree Ganesh Fabricators")  # T3.2: a quote needs the configured business name


def costed_store():
    """A seeded store with one costed enquiry (buyer price 120). Returns (store, enquiry_id, result)."""
    s = _seeded_store()
    eid = s.add_enquiry(Enquiry(id=s.new_id("enq"), buyer_id="b_auto", product="MS brackets", qty=500, place="Pune",
                                freight_payer="buyer", buyer_price=D("120"), created_at=NOW))
    llm = LazyLLM([{"tool": "cost_enquiry", "input": {"enquiry_id": eid}}, {"text": "costed"}])
    run_agent(AgentEvent(id="ev_c", kind=EventKind.enquiry_created, enquiry_id=eid, created_at=NOW),
              s, llm, build_registry())
    return s, eid, s.get_result(eid)


def price(r, name):
    return next(p.price for p in r.price_points if p.name == name)


def owner_quote_run(text, price_per_piece):
    """The owner tells the agent which price to quote, after the enquiry was costed."""
    s, eid, r = costed_store()
    llm = LazyLLM([{"tool": "notify_owner", "input": {"text": "Drafting the quote at your price."}},
                   {"tool": "draft_quote", "input": {"enquiry_id": eid, "price_per_piece": price_per_piece}},
                   {"text": "done"}])
    run = run_agent(AgentEvent(id="ev_o", kind=EventKind.owner_message, text=text, created_at=NOW),
                    s, llm, build_registry())
    return s, r, run


# ---------------------------------------------------------------- unit: set_quote_price
def test_model_price_that_is_not_the_suggested_is_replaced_by_it():
    s, eid, r = costed_store()
    args, note = set_quote_price("draft_quote", {"enquiry_id": eid, "price_per_piece": "120"}, s, set())
    assert args == {"enquiry_id": eid, "price_per_piece": str(price(r, "suggested"))}
    assert note.startswith("[G14] price 120 replaced by the suggested price")


def test_suggested_price_and_owner_price_are_kept():
    s, eid, r = costed_store()
    sug = str(price(r, "suggested"))
    for asked, owner_named in ((sug, set()), (sug + "0", set()), ("130", {D("130")})):
        args = {"enquiry_id": eid, "price_per_piece": asked, "valid_days": 5}
        assert set_quote_price("draft_quote", args, s, owner_named) == (args, None)


def test_only_draft_quote_and_only_after_costing():
    s, eid, _ = costed_store()
    args = {"enquiry_id": eid, "price_per_piece": "120"}
    assert set_quote_price("price_check", args, s, set()) == (args, None)
    uncosted = {"enquiry_id": "enq_nope", "price_per_piece": "120"}
    assert set_quote_price("draft_quote", uncosted, s, set()) == (uncosted, None)  # draft_quote refuses it


def test_only_the_owners_own_message_can_name_a_price():
    assert owner_prices(AgentEvent(id="e", kind=EventKind.owner_message, text="quote 130 bhejo",
                                   created_at=NOW)) == {D("130")}
    assert owner_prices(buyer_event()) == set()  # the buyer's 120 is not the owner's price
    assert owner_prices(AgentEvent(id="e", kind=EventKind.enquiry_created, created_at=NOW)) == set()


# ---------------------------------------------------------------- through the loop
def test_buyer_run_drafts_at_the_suggested_price_not_the_buyers():
    s = _seeded_store()
    enq = lambda: next(iter(s.enquiries))  # noqa: E731
    llm = LazyLLM([
        {"tool": "extract_enquiry", "input": {"text": BUYER_MSG}},
        {"tool": "create_enquiry", "input": {"product": "MS brackets", "qty": 500, "place": "Pune",
                                             "freight_payer": "buyer", "buyer_price": "120"}},
        {"tool": "cost_enquiry", "input": {"enquiry_id": enq}},
        {"tool": "notify_owner", "input": {"text": "Brackets costed, quote drafted for your approval."}},
        {"tool": "draft_quote", "input": {"enquiry_id": enq, "price_per_piece": "120"}},  # the live mistake
    ], extractions={"EnquiryRead": [EnquiryRead(product="MS brackets", qty=500, place="Pune",
                                                freight_payer="buyer", buyer_price=D("120"))]})
    run = run_agent(buyer_event(), s, llm, build_registry())
    sug = price(s.get_result(enq()), "suggested")
    (a,) = s.approvals.values()
    assert run.status == "waiting_approval" and a.args["price_per_piece"] == str(sug)
    assert str(sug) in a.preview_text
    (call,) = [st for st in s.steps if st.run_id == run.id and st.name == "draft_quote"
               and st.type == StepType.tool_call]
    assert call.payload["input"]["price_per_piece"] == str(sug) and "G14" in call.payload["price_set"]


def test_owner_named_price_above_the_floor_is_quoted():
    s, r, run = owner_quote_run("Pune Auto ko 130 pe quote bhejo", "130")
    (a,) = [x for x in s.approvals.values() if x.action == "send_quote"]
    assert run.status == "waiting_approval" and a.args["price_per_piece"] == "130"


def test_owner_named_price_below_the_floor_is_still_refused_G5():
    s, r, run = owner_quote_run("Pune Auto ko 110 pe quote bhejo", "110")
    assert D("110") < r.walk_away
    assert not [x for x in s.approvals.values() if x.action == "send_quote"]
    assert any(st.type == StepType.guardrail_block and "G5" in st.summary for st in s.steps if st.run_id == run.id)


def test_a_price_the_owner_did_not_name_is_replaced_even_in_an_owner_message():
    s, r, run = owner_quote_run("Pune Auto ka quote bana do", "121")
    (a,) = [x for x in s.approvals.values() if x.action == "send_quote"]
    assert a.args["price_per_piece"] == str(price(r, "suggested"))
