"""G14: draft_quote is at the engine's suggested price unless the owner named another one; the owner's price still
passes the floor check (G5). Runs with NO API key (FakeLLM). OWNER: Pallavi.
Found live: the agent drafted at 120 (the buyer's price) instead of the suggested 126.73."""
from datetime import datetime
from decimal import Decimal as D

import pytest

from agent.loop import owner_prices, run_agent, set_quote_price
from agent.owner_price import OwnerPrice
from agent.registry import build_registry
from agent.tests.test_enquiry_flow import BUYER_MSG, LazyLLM, buyer_event
from agent.tools.action_tools import DraftQuoteIn
from agent.tools.read_tools import EnquiryRead
from api.deps import _seeded_store
from engine import cost_enquiry
from shared.models import AgentEvent, Enquiry, EventKind, StepType, ToolResult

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
def q(eid, price_per_piece, **kw):
    return DraftQuoteIn(enquiry_id=eid, price_per_piece=price_per_piece, **kw)


def test_model_price_that_is_not_the_suggested_is_replaced_by_it():
    s, eid, r = costed_store()
    notes = []
    out = set_quote_price("draft_quote", q(eid, "120"), s, OwnerPrice(), notes)
    assert out.price_per_piece == price(r, "suggested") and out.enquiry_id == eid
    assert notes == [f"[G14] price 120 replaced by {price(r, 'suggested')}, the suggested price: "
                     "only the owner can name another price"]


def test_with_one_owner_price_a_different_model_price_becomes_the_owners():
    s, eid, r = costed_store()
    for asked in ("125", str(price(r, "suggested")), "120"):  # any other price, the suggested one included
        notes = []
        out = set_quote_price("draft_quote", q(eid, asked), s, OwnerPrice([D("130")]), notes)
        assert out.price_per_piece == D("130") and out.enquiry_id == eid
        assert notes == [f"[G14] price {asked} replaced by 130, the price the owner named in their message"]


def test_suggested_price_and_owner_price_are_kept():
    s, eid, r = costed_store()
    sug = str(price(r, "suggested"))
    for asked, owner in ((sug, OwnerPrice()), (sug + "0", OwnerPrice()), ("130", OwnerPrice([D("130")])),
                         ("130.00", OwnerPrice([D("130")]))):
        args, notes = q(eid, asked, valid_days=5), []
        assert set_quote_price("draft_quote", args, s, owner, notes) is args and notes == []


def test_only_draft_quote_and_only_after_costing():
    s, eid, _ = costed_store()
    args = q(eid, "120")
    assert set_quote_price("price_check", args, s, OwnerPrice(), []) is args
    uncosted = q("enq_nope", "120")
    assert set_quote_price("draft_quote", uncosted, s, OwnerPrice(), []) is uncosted  # draft_quote refuses it


def test_zero_and_negative_prices_are_refused_never_replaced():
    s, eid, _ = costed_store()
    for bad in ("0", "-5", "-124.20"):
        notes = []
        res = set_quote_price("draft_quote", q(eid, bad), s, OwnerPrice(), notes)
        assert isinstance(res, ToolResult) and not res.ok and res.error.startswith("[G14] price_per_piece must be "
                                                                                     "a positive amount")
        assert notes == []


def test_several_owner_prices_are_refused_not_guessed():
    s, eid, r = costed_store()
    for asked in ("110", "118", str(price(r, "suggested"))):
        res = set_quote_price("draft_quote", q(eid, asked), s, OwnerPrice([D("110"), D("118")]), [])
        assert isinstance(res, ToolResult) and "several prices (110, 118)" in res.error


def test_only_the_owners_own_message_can_name_a_price():
    assert owner_prices(AgentEvent(id="e", kind=EventKind.owner_message, text="quote 130 bhejo",
                                   created_at=NOW)).prices == [D("130")]
    assert owner_prices(buyer_event()).prices == []  # the buyer's 120 is not the owner's price
    assert owner_prices(AgentEvent(id="e", kind=EventKind.enquiry_created, created_at=NOW)).prices == []


# ---------------------------------------------------------------- G14 runs inside registry.run (after G1/G2)
def owner_draft(s, raw_input, text="Pune Auto ka quote bana do"):
    """One owner-message run whose model calls notify_owner, then draft_quote with `raw_input` exactly."""
    llm = LazyLLM([{"tool": "notify_owner", "input": {"text": "Drafting the quote."}},
                   {"tool": "draft_quote", "input": raw_input}, {"text": "done"}])
    run = run_agent(AgentEvent(id="ev_o", kind=EventKind.owner_message, text=text, created_at=NOW),
                    s, llm, build_registry())
    (res,) = [st for st in s.steps if st.run_id == run.id and st.name == "draft_quote"
              and st.type == StepType.tool_result]
    return res


@pytest.mark.parametrize("raw_input, error_start", [
    ({"enquiry_id": 123, "price_per_piece": "130"}, "invalid input"),            # id not a string (G2)
    ({"enquiry_id": {"id": "x"}, "price_per_piece": "130"}, "invalid input"),    # id an object (G2)
    ({"enquiry_id": None, "price_per_piece": "130"}, "invalid input"),           # id null (G2)
    ({"enquiry_id": "enq_nope; drop", "price_per_piece": "130"}, "cost_enquiry must run first"),  # no such enquiry
    ({"price_per_piece": "130"}, "invalid input"),                               # id missing (G2)
    ({"enquiry_id": "ENQ", "price_per_piece": "abc"}, "invalid input"),          # non-numeric (G2)
    ({"enquiry_id": "ENQ", "price_per_piece": "12O"}, "invalid input"),          # letter O, not zero (G2)
    ({"enquiry_id": "ENQ", "price_per_piece": "NaN"}, "invalid input"),          # (G2)
    ({"enquiry_id": "ENQ", "price_per_piece": None}, "invalid input"),           # (G2)
    ({"enquiry_id": "ENQ"}, "invalid input"),                                    # price missing (G2)
    ({"enquiry_id": "ENQ", "price_per_piece": "-5"}, "[G14] price_per_piece must be a positive amount"),
    ({"enquiry_id": "ENQ", "price_per_piece": "0"}, "[G14] price_per_piece must be a positive amount"),
])
def test_malformed_draft_quote_input_is_rejected_never_replaced_or_raised(raw_input, error_start):
    s, eid, _ = costed_store()
    raw = {k: (eid if v == "ENQ" else v) for k, v in raw_input.items()}
    res = owner_draft(s, raw)
    assert res.payload["ok"] is False and res.payload["error"].startswith(error_start)
    assert "price_set" not in res.payload  # nothing was replaced
    assert not [a for a in s.approvals.values() if a.action == "send_quote"]


def test_a_store_error_inside_G14_is_a_tool_error_not_a_crash():
    s, eid, _ = costed_store()

    def boom(_):
        raise RuntimeError("database gone")
    s.get_result = boom
    res = owner_draft(s, {"enquiry_id": eid, "price_per_piece": "130"})
    assert res.payload["ok"] is False and res.payload["error"] == "RuntimeError: database gone"


def test_G14_runs_only_after_G1_a_supplier_message_never_reaches_it():
    s, eid, _ = costed_store()
    llm = LazyLLM([{"tool": "draft_quote", "input": {"enquiry_id": eid, "price_per_piece": "-5"}}, {"text": "x"}])
    run = run_agent(AgentEvent(id="ev_s", kind=EventKind.inbound_message, party_id="s_sharma", text="rate 84",
                               created_at=NOW), s, llm, build_registry())
    blocks = [st.name for st in s.steps if st.run_id == run.id and st.type == StepType.guardrail_block]
    assert blocks == ["G1"]


def test_owner_names_two_prices_draft_is_refused_and_owner_asked():
    s, eid, r = costed_store()
    res = owner_draft(s, {"enquiry_id": eid, "price_per_piece": "118"}, text="Pune Auto ko 110 ya 118 pe bhejo")
    assert res.payload["error"].startswith("[G14] the owner named several prices (110, 118)")
    assert not [a for a in s.approvals.values() if a.action == "send_quote"]


def test_owner_quantity_is_not_a_price():
    s, eid, r = costed_store()
    res = owner_draft(s, {"enquiry_id": eid, "price_per_piece": "500"}, text="Pune Auto 500 wala quote bhejo")
    (a,) = [x for x in s.approvals.values() if x.action == "send_quote"]
    assert a.args["price_per_piece"] == str(price(r, "suggested")) and "G14" in res.payload["price_set"]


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
    (res,) = [st for st in s.steps if st.run_id == run.id and st.name == "draft_quote"
              and st.type == StepType.tool_result]
    assert res.payload["ok"] and res.payload["price_set"].startswith("[G14] price 120 replaced")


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


def test_owner_price_replaces_a_different_model_price_through_the_loop():
    s, eid, r = costed_store()
    res = owner_draft(s, {"enquiry_id": eid, "price_per_piece": "121"}, text="Pune Auto ko 130 pe quote bhejo")
    (a,) = [x for x in s.approvals.values() if x.action == "send_quote"]
    assert a.args["price_per_piece"] == "130" and "Rs 130" in a.preview_text
    assert res.payload["price_set"] == "[G14] price 121 replaced by 130, the price the owner named in their message"


def test_owner_price_below_the_floor_replaces_the_model_price_and_G5_refuses_it():
    s, eid, r = costed_store()
    res = owner_draft(s, {"enquiry_id": eid, "price_per_piece": str(price(r, "suggested"))}, text="quote 110")
    assert D("110") < r.walk_away
    assert res.payload["error"].startswith("[G5]")  # the model's suggested price became 110, and G5 refused it
    assert not [a for a in s.approvals.values() if a.action == "send_quote"]



def test_quote_500_brackets_names_no_price_so_the_suggested_price_is_used():
    s, eid, r = costed_store()
    res = owner_draft(s, {"enquiry_id": eid, "price_per_piece": "500"}, text="quote 500 brackets")
    (a,) = [x for x in s.approvals.values() if x.action == "send_quote"]
    assert a.args["price_per_piece"] == str(price(r, "suggested")) and "the suggested price" in res.payload["price_set"]


def test_quote_500_brackets_at_125_means_125():
    s, eid, r = costed_store()
    owner_draft(s, {"enquiry_id": eid, "price_per_piece": str(price(r, "suggested"))},
                text="quote 500 brackets at 125")
    (a,) = [x for x in s.approvals.values() if x.action == "send_quote"]
    assert a.args["price_per_piece"] == "125"


def test_stored_product_name_makes_a_quantity_in_owner_prices():
    s, eid, r = costed_store()  # the stored enquiry is for "MS brackets"
    assert owner_prices(AgentEvent(id="e", kind=EventKind.owner_message, text="quote 500 MS brackets",
                                   created_at=NOW), s).prices == []


@pytest.mark.parametrize("text", [
    "don't quote 500 brackets at 125",
    "quote 130 per kg",
    "quote 130-140 per piece",
    "quote 130/kg",
    "quote 130 rs/kg",
    "quote 130 rupees per kg",
    "quote 110 mat karo",
    "110 pe mat bhejo",
    "quote mat bhejo",
])
def test_unclear_or_negated_owner_instruction_never_drafts(text):
    s, eid, _ = costed_store()
    res = owner_draft(s, {"enquiry_id": eid, "price_per_piece": "130"}, text=text)
    assert res.payload["error"].startswith("[G14]")
    assert not [a for a in s.approvals.values() if a.action == "send_quote"]


def test_affirmative_correction_after_hinglish_negation_drafts_new_price():
    s, eid, _ = costed_store()
    owner_draft(s, {"enquiry_id": eid, "price_per_piece": "130"},
                text="quote 110 mat karo, quote 130")
    (approval,) = [a for a in s.approvals.values() if a.action == "send_quote"]
    assert approval.args["price_per_piece"] == "130"
