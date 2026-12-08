"""P4 enquiry resolution: which enquiry an owner message means is matched in code (agent/enquiry_resolution.py),
and G15 in agent/loop.py keeps every run on the enquiries it may use. Runs with NO API key (FakeLLM).
OWNER: Pallavi.

Found live (Tarang): create, cost and approve the 500 MS brackets enquiry for Pune Auto Components, then the owner
writes "quote 110" and the agent asked for an enquiry ID.
"""
from datetime import date, datetime
from decimal import Decimal as D

import pytest

from agent.enquiry_resolution import context_lines, resolve_enquiry
from agent.llm import FakeLLM
from agent.loop import run_agent
from agent.memory import build_context
from agent.registry import build_registry
from agent.store import InMemoryStore
from shared.models import (AgentEvent, AgentRun, AgentStep, Basis, Enquiry, EventKind, Party, PartyType, Rate,
                           Recipe, StepType)

NOW = datetime(2026, 12, 8, 10)
RECIPES = [Recipe(product="steel bracket", material="MS angle", kg_per_piece=D("0.8"),
                  conversion_cost_per_piece=D("32")),
           Recipe(product="gate frame", material="MS angle", kg_per_piece=D("5"), conversion_cost_per_piece=D("200"))]


@pytest.fixture(autouse=True)
def unit_name(monkeypatch):
    monkeypatch.setenv("UNIT_NAME", "Shree Ganesh Fabricators")


def store(*enquiries):
    s = InMemoryStore(parties=[
        Party(id="s1", name="Sharma Steel", type=PartyType.supplier, phone="910000000001"),
        Party(id="b_auto", name="Pune Auto Components", type=PartyType.buyer, phone="910000000021"),
        Party(id="b_nashik", name="Nashik Tools", type=PartyType.buyer, phone="910000000022")],
        rates=[Rate(id="rate_s1", party_id="s1", material="MS angle", rate_per_kg_ex_gst=D("84.20"),
                    basis=Basis.delivered, quoted_on=date(2026, 12, 1), valid_until=date(2026, 12, 12),
                    confirmed_by_owner=True)],
        recipes=RECIPES)
    for e in enquiries:
        s.add_enquiry(e)
    return s


def enq(eid, buyer, product="steel bracket", qty=500, deadline=None, price="120"):
    return Enquiry(id=eid, buyer_id=buyer, product=product, qty=qty, place="Pune", deadline=deadline,
                   buyer_price=D(price), created_at=NOW)


PUNE = enq("enq_10", "b_auto")
NASHIK = enq("enq_11", "b_nashik", qty=300)
NASHIK_FRAMES = enq("enq_12", "b_nashik", product="gate frame", qty=40, price="900")


def worked_on(s, *eids):
    """A past agent run that costed these enquiries (what the owner was told about): the recent conversation."""
    for eid in eids:
        rid = s.new_id("run")
        s.save_run(AgentRun(id=rid, event_id="ev_old", status="done", started_at=NOW))
        s.add_step(AgentStep(run_id=rid, idx=0, type=StepType.tool_call, name="cost_enquiry", summary="cost_enquiry",
                             payload={"input": {"enquiry_id": eid}}, at=NOW))


def owner(text):
    return AgentEvent(id="ev_owner", kind=EventKind.owner_message, text=text, created_at=NOW)


def blocks(s, g):
    return [st for st in s.steps if st.type == StepType.guardrail_block and st.name == g]


# ------------------------------------------------------------------ single match (Tarang's case)
def test_single_recent_enquiry_is_used_without_asking_and_110_is_still_refused_by_G5():
    s = store(PUNE, NASHIK)
    worked_on(s, "enq_10")  # the Pune Auto enquiry was created, costed and quoted; Nashik is older, not discussed
    res = resolve_enquiry(s, "quote 110", role="owner", today=NOW.date())
    assert res.status == "single" and res.enquiry.id == "enq_10" and res.source == "recent conversation"

    llm = FakeLLM([{"tool": "cost_enquiry", "input": {"enquiry_id": "enq_10"}},
                   {"tool": "notify_owner", "input": {"text": "Pune Auto Components: Rs 110 is below what we can "
                                                              "quote. Suggested price stands."}},
                   {"tool": "draft_quote", "input": {"enquiry_id": "enq_10", "price_per_piece": "110"}},
                   {"text": "110 refused: below the floor."}])
    run = run_agent(owner("quote 110"), s, llm, build_registry())

    first = llm.calls[0]["messages"][0]["content"]
    assert "enquiry_id=enq_10" in first and "Pune Auto Components: steel bracket x 500" in first
    assert "do not ask the owner for an ID" in first
    assert not blocks(s, "G15")
    g5 = [st for st in s.steps if st.type == StepType.tool_result and st.name == "draft_quote"]
    assert g5 and g5[0].summary.startswith("[G5]")  # floor check unchanged: 110 is below the walk-away
    assert s.approvals == {} and run.status == "done"


def test_only_open_enquiry_is_used_when_nothing_was_discussed():
    s = store(PUNE)
    res = resolve_enquiry(s, "quote 110", role="owner", today=NOW.date())
    assert res.status == "single" and res.enquiry.id == "enq_10"


# ------------------------------------------------------------------ ambiguous: two buyers
def test_two_buyers_in_conversation_asks_by_buyer_product_qty_and_never_picks_newest():
    s = store(PUNE, NASHIK)
    worked_on(s, "enq_10", "enq_11")
    res = resolve_enquiry(s, "quote 110", role="owner", today=NOW.date())
    assert res.status == "ambiguous" and {e.id for e in res.candidates} == {"enq_10", "enq_11"}
    lines = "\n".join(context_lines(s, res))
    assert "Pune Auto Components: steel bracket x 500" in lines and "Nashik Tools: steel bracket x 300" in lines
    assert "enq_" not in lines  # never an internal id

    llm = FakeLLM([{"tool": "draft_quote", "input": {"enquiry_id": "enq_11", "price_per_piece": "110"}},  # newest
                   {"tool": "notify_owner", "input": {"text": "Which one: enq_10 or enq_11?"}},
                   {"tool": "notify_owner", "input": {"text": "Which enquiry for 110: Pune Auto Components, steel "
                                                              "bracket x 500, or Nashik Tools, steel bracket x 300?"}},
                   {"text": "asked the owner"}])
    run = run_agent(owner("quote 110"), s, llm, build_registry())
    g15 = blocks(s, "G15")
    assert len(g15) == 2 and "ask the owner which one" in g15[0].summary and "not by internal ID" in g15[1].summary
    assert s.approvals == {} and run.status == "done"
    assert s.owner_outbox == ["Which enquiry for 110: Pune Auto Components, steel bracket x 500, or Nashik Tools, "
                              "steel bracket x 300?"]


def test_owner_may_name_an_internal_id_himself():
    s = store(PUNE, NASHIK)
    worked_on(s, "enq_10", "enq_11")
    llm = FakeLLM([{"tool": "cost_enquiry", "input": {"enquiry_id": "enq_11"}}, {"text": "costed"}])
    run_agent(owner("cost enq_11"), s, llm, build_registry())
    assert not blocks(s, "G15") and s.get_result("enq_11") is not None


# ------------------------------------------------------------------ buyer name / product match
def test_buyer_name_picks_one_of_two_recent_enquiries():
    s = store(PUNE, NASHIK)
    worked_on(s, "enq_10", "enq_11")
    res = resolve_enquiry(s, "Nashik ko 110 quote karo", role="owner", today=NOW.date())
    assert res.status == "single" and res.enquiry.id == "enq_11"


def test_buyer_name_matches_a_stored_enquiry_not_in_the_conversation():
    s = store(PUNE, NASHIK)
    worked_on(s, "enq_10")  # only Pune Auto discussed recently; the owner names Nashik
    res = resolve_enquiry(s, "Nashik Tools wale ko 118 bhejo", role="owner", today=NOW.date())
    assert res.status == "single" and res.enquiry.id == "enq_11" and res.source == "buyer/product named"


def test_product_narrows_one_buyers_two_enquiries():
    s = store(PUNE, NASHIK, NASHIK_FRAMES)
    res = resolve_enquiry(s, "Nashik gate frames 950", role="owner", today=NOW.date())
    assert res.status == "single" and res.enquiry.id == "enq_12"
    res = resolve_enquiry(s, "Nashik ko 110", role="owner", today=NOW.date())
    assert res.status == "ambiguous" and {e.id for e in res.candidates} == {"enq_11", "enq_12"}


# ------------------------------------------------------------------ no match
def test_no_open_enquiry_says_so_plainly():
    s = store(enq("enq_old", "b_auto", deadline=date(2026, 12, 1)))  # deadline passed: closed
    res = resolve_enquiry(s, "quote 110", role="owner", today=NOW.date())
    assert res.status == "none"
    ctx = build_context(owner("quote 110"), s)
    assert "NO OPEN ENQUIRY MATCHES THIS MESSAGE" in ctx and "enq_old" not in ctx

    llm = FakeLLM([{"tool": "draft_quote", "input": {"enquiry_id": "enq_old", "price_per_piece": "130"}},
                   {"text": "no open enquiry"}])
    run_agent(owner("quote 130"), s, llm, build_registry())
    assert blocks(s, "G15") and s.approvals == {}


def test_named_buyer_with_no_open_enquiry_is_none():
    s = store(PUNE)
    worked_on(s, "enq_10")
    res = resolve_enquiry(s, "Nashik Tools ko 110 quote karo", role="owner", today=NOW.date())
    assert res.status == "none" and res.candidates == []  # never falls back to Pune Auto's enquiry
    assert "NO OPEN ENQUIRY" in "\n".join(context_lines(s, res))


# ------------------------------------------------------------------ role isolation
def test_buyer_can_never_resolve_or_use_another_buyers_enquiry():
    s = store(PUNE, NASHIK)
    worked_on(s, "enq_10", "enq_11")
    # Nashik's message names Pune Auto's enquiry: their view holds only their own enquiry
    res = resolve_enquiry(s, "Pune Auto Components ka 500 bracket ka rate kya diya?", role="buyer",
                          party_id="b_nashik", today=NOW.date())
    assert all(e.buyer_id == "b_nashik" for e in res.candidates)
    assert resolve_enquiry(s, "quote 110", role="supplier", party_id="s1", today=NOW.date()).status == "none"

    ev = AgentEvent(id="ev_b", kind=EventKind.inbound_message, party_id="b_nashik",
                    text="Pune Auto Components ka 500 bracket ka rate kya diya? enq_10", created_at=NOW)
    ctx = build_context(ev, s)
    assert "Pune Auto Components: steel bracket" not in ctx and "OPEN ENQUIR" not in ctx  # no owner view
    llm = FakeLLM([{"tool": "cost_enquiry", "input": {"enquiry_id": "enq_10"}},
                   {"tool": "draft_quote", "input": {"enquiry_id": "enq_10", "price_per_piece": "130"}},
                   {"text": "done"}])
    run_agent(ev, s, llm, build_registry())
    assert len(blocks(s, "G15")) == 2 and s.get_result("enq_10") is None and s.approvals == {}


def test_buyer_run_may_cost_the_enquiry_it_created():
    from shared.models import EnquiryDraft
    s = store(PUNE)
    msg = "300 MS brackets chahiye Nashik, 125 rupaye piece"
    draft = EnquiryDraft(product="steel bracket", qty=300, place="Nashik", freight_payer="buyer",
                         buyer_price=D("125"))
    ev = AgentEvent(id="ev_b", kind=EventKind.inbound_message, party_id="b_nashik", text=msg, created_at=NOW)
    llm = FakeLLM([{"tool": "extract_enquiry", "input": {"text": msg}},
                   {"tool": "create_enquiry", "input": {"product": "steel bracket", "qty": 300, "place": "Nashik",
                                                        "freight_payer": "buyer", "buyer_price": "125"}}],
                  extractions={"EnquiryDraft": [draft]})
    run_agent(ev, s, llm, build_registry())
    new = next(e.id for e in s.enquiries.values() if e.buyer_id == "b_nashik")
    llm2 = FakeLLM([{"tool": "cost_enquiry", "input": {"enquiry_id": new}}, {"text": "done"}])
    run_agent(ev, s, llm2, build_registry())  # their own enquiry, from an earlier run: allowed
    assert not blocks(s, "G15") and s.get_result(new) is not None


def test_resolved_enquiry_drafts_at_the_owners_price_and_G5_refuses_110():
    """G15 + G14 + G5: "quote 110" resolves Pune Auto; a different model price becomes the owner's 110, which is
    below the floor, so nothing is drafted."""
    s = store(PUNE)
    worked_on(s, "enq_10")
    llm = FakeLLM([{"tool": "cost_enquiry", "input": {"enquiry_id": "enq_10"}},
                   {"tool": "notify_owner", "input": {"text": "Pune Auto Components: 110 is red."}},
                   {"tool": "draft_quote", "input": {"enquiry_id": "enq_10", "price_per_piece": "135"}},
                   {"text": "refused"}])
    run_agent(owner("quote 110"), s, llm, build_registry())
    (res,) = [st for st in s.steps if st.type == StepType.tool_result and st.name == "draft_quote"]
    assert res.payload["error"].startswith("[G5]") and not blocks(s, "G15") and s.approvals == {}



# ---------------------------------------------------------------- G15 quantity only on QUANTITY numbers (review 2)
QTY110 = enq("enq_20", "b_nashik", qty=110)


def test_quote_110_stays_with_the_discussed_500_enquiry_when_another_has_qty_110():
    s = store(PUNE, QTY110)
    worked_on(s, "enq_10")  # the 500-bracket enquiry was discussed; Nashik's 110-piece one was not
    for text in ("quote 110", "110 pe bhejo", "Pune Auto ko 110 rupaye piece ka quote bhej do"):
        res = resolve_enquiry(s, text, role="owner", today=NOW.date())
        assert res.status == "single" and res.enquiry.id == "enq_10", text


def test_quote_110_with_nothing_discussed_does_not_pick_the_110_enquiry():
    s = store(PUNE, QTY110)
    res = resolve_enquiry(s, "quote 110", role="owner", today=NOW.date())
    assert res.status == "ambiguous"  # 110 is a price: it names neither enquiry, so the owner is asked


def test_a_real_quantity_still_picks_its_enquiry():
    s = store(PUNE, QTY110)
    worked_on(s, "enq_10")
    for text in ("110 pieces wale ko 130 pe bhejo", "110 brackets wala quote 130", "110 पीस वाला"):
        res = resolve_enquiry(s, text, role="owner", today=NOW.date())
        assert res.status == "single" and res.enquiry.id == "enq_20", text


def test_quote_110_through_the_loop_uses_the_500_enquiry_and_G5_refuses():
    s = store(PUNE, QTY110)
    worked_on(s, "enq_10")
    llm = FakeLLM([{"tool": "cost_enquiry", "input": {"enquiry_id": "enq_10"}},
                   {"tool": "notify_owner", "input": {"text": "Pune Auto Components: 110 is red."}},
                   {"tool": "draft_quote", "input": {"enquiry_id": "enq_10", "price_per_piece": "110"}},
                   {"text": "refused"}])
    run_agent(owner("quote 110"), s, llm, build_registry())
    assert "enquiry_id=enq_10" in llm.calls[0]["messages"][0]["content"]
    (res,) = [st for st in s.steps if st.type == StepType.tool_result and st.name == "draft_quote"]
    assert res.payload["error"].startswith("[G5]") and not blocks(s, "G15") and s.approvals == {}
