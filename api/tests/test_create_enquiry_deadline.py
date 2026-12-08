"""create_enquiry keeps the buyer's deadline (for P4 deadlines, PR #33). OWNER: Tarang.

The deadline uses the representation Enquiry and EnquiryDraft already share: Optional[date] (JSON "YYYY-MM-DD").
No default, no relative dates: omitted or null stays None (law 3). Runs on InMemoryStore and SqlStore (temp SQLite),
through the real registry and loop with a scripted FakeLLM. Nothing leaves the machine.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal as D

import pytest

from agent.llm import FakeLLM, gemini_schema
from agent.loop import run_agent
from agent.tools.read_tools import EnquiryRead
from agent.registry import ToolContext, build_registry
from api.deps import _seeded_store
from shared.models import AgentEvent, EnquiryDraft, EventKind, StepType

OWNER = "910000000099"
NOW = datetime(2026, 12, 8, 10, 0)
BASE = {"product": "MS brackets", "qty": 500, "place": "Pune", "freight_payer": "buyer", "buyer_price": "120"}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("UNIT_NAME", "Shree Ganesh Fabricators")
    monkeypatch.setenv("OWNER_PHONE", OWNER)
    monkeypatch.setenv("WHATSAPP_DRY_RUN", "1")


@pytest.fixture(params=["memory", "sql"])
def store(request, tmp_path):
    if request.param == "memory":
        yield _seeded_store()
        return
    from api.store_sql import SqlStore
    s = SqlStore(f"sqlite:///{(tmp_path / 'deadline.db').as_posix()}", owner_phone=OWNER)
    s.seed()
    yield s
    s.close()


def buyer_event(text="500 MS brackets chahiye, Pune, 20 December tak. 120 rupaye piece?"):
    return AgentEvent(id="ev_buyer", kind=EventKind.inbound_message, party_id="b_auto", text=text, created_at=NOW)


def run_tool(store, raw):
    reg = build_registry()
    ctx = ToolContext(run_id="run_t", event=buyer_event(), store=store, llm=None, settings=store.settings(),
                      seen_numbers=set())
    return reg.run("create_enquiry", raw, ctx)


# ---------------------------------------------------------------- tool input and storage
def test_explicit_deadline_is_stored_as_a_date(store):
    res = run_tool(store, {**BASE, "deadline": "2026-12-20"})
    assert res.ok, res.error
    e = store.get_enquiry(res.data["enquiry_id"])
    assert e.deadline == date(2026, 12, 20) and type(e.deadline) is date
    assert e.buyer_id == "b_auto" and e.qty == 500 and e.buyer_price == D("120")


@pytest.mark.parametrize("raw", [BASE, {**BASE, "deadline": None}], ids=["omitted", "null"])
def test_missing_deadline_stays_unknown(store, raw):
    res = run_tool(store, raw)
    assert res.ok, res.error
    assert store.get_enquiry(res.data["enquiry_id"]).deadline is None


@pytest.mark.parametrize("bad", ["next friday", "20/12/2026", "2026-02-30", "2026-13-01", "10 din", ""])
def test_malformed_deadline_is_refused_and_nothing_is_stored(store, bad):
    before = len(store.list_enquiries())
    res = run_tool(store, {**BASE, "deadline": bad})
    assert not res.ok and res.error.startswith("invalid input") and "deadline" in res.error
    assert len(store.list_enquiries()) == before


def test_deadline_survives_reopening_the_sqlite_store(tmp_path):
    from api.store_sql import SqlStore
    url = f"sqlite:///{(tmp_path / 'reopen.db').as_posix()}"
    s = SqlStore(url, owner_phone=OWNER)
    s.seed()
    with_dl = run_tool(s, {**BASE, "deadline": "2026-12-20"}).data["enquiry_id"]
    without = run_tool(s, BASE).data["enquiry_id"]
    s.close()
    s2 = SqlStore(url, owner_phone=OWNER)
    try:
        assert s2.get_enquiry(with_dl).deadline == date(2026, 12, 20)
        assert s2.get_enquiry(without).deadline is None
        assert {e.id: e.deadline for e in s2.list_enquiries()} == {with_dl: date(2026, 12, 20), without: None}
    finally:
        s2.close()


# ---------------------------------------------------------------- schema offered to the model
def test_tool_schema_offers_an_optional_nullable_date():
    (tool,) = build_registry().claude_tools(["create_enquiry"])
    schema = tool["input_schema"]
    assert schema["additionalProperties"] is False
    assert "deadline" in schema["properties"] and "deadline" not in schema.get("required", [])
    kinds = schema["properties"]["deadline"]["anyOf"]
    assert {"type": "string", "format": "date"} in kinds and {"type": "null"} in kinds
    assert set(schema["required"]) == {"product", "qty", "place", "freight_payer"}  # unchanged
    g = gemini_schema(schema)["properties"]["deadline"]  # what Gemini actually receives
    assert "date" in json.dumps(g) and "null" in json.dumps(g)


# ---------------------------------------------------------------- whole buyer run: isolation, costing, approval
def test_buyer_run_with_deadline_costs_and_drafts_as_before(store, monkeypatch):
    from api import whatsapp
    sent = []
    monkeypatch.setattr(whatsapp, "send_text", lambda to, body: sent.append((to, body)))
    draft = EnquiryDraft(product="MS brackets", qty=500, place="Pune", freight_payer="buyer", buyer_price=D("120"),
                         deadline=date(2026, 12, 20))
    enq = lambda: store.list_enquiries()[0].id  # noqa: E731 - the enquiry this run created

    class Lazy(FakeLLM):
        def chat(self, system, messages, tools):
            if self.script and isinstance(self.script[0], dict) and "input" in self.script[0]:
                self.script[0]["input"] = {k: (v() if callable(v) else v) for k, v in self.script[0]["input"].items()}
            return super().chat(system, messages, tools)

    llm = Lazy([
        {"tool": "extract_enquiry", "input": {"text": buyer_event().text}},
        {"tool": "create_enquiry", "input": {**BASE, "deadline": "2026-12-20"}},
        {"tool": "cost_enquiry", "input": {"enquiry_id": enq}},
        {"tool": "notify_owner", "input": {"text": "Pune Auto: 500 brackets at Rs 120. Drafting quote at 120."}},
        {"tool": "draft_quote", "input": {"enquiry_id": enq, "price_per_piece": "120"}},
    ], extractions={"EnquiryDraft": [draft]})
    run = run_agent(buyer_event(), store, llm, build_registry())

    steps = store.steps_for(run.id)
    assert not [st for st in steps if st.type == StepType.guardrail_block]  # G15 lets the buyer use its own enquiry
    assert run.status == "waiting_approval"
    e = store.list_enquiries()[0]
    assert e.deadline == date(2026, 12, 20) and e.buyer_id == "b_auto"
    (a,) = store.list_approvals("pending")
    assert a.action == "send_quote" and a.to_party_id == "b_auto"
    assert set(a.args) == {"enquiry_id", "price_per_piece", "valid_until"}  # approval args unchanged by deadline
    assert sent == []


def test_another_buyer_still_cannot_use_an_enquiry_with_a_deadline(store):
    """G15 role isolation is unchanged: a different buyer's run may not cost this buyer's enquiry."""
    eid = run_tool(store, {**BASE, "deadline": "2026-12-20"}).data["enquiry_id"]
    from agent.enquiry_resolution import allowed_enquiry_ids
    from agent.loop import check_enquiry_scope
    ev = AgentEvent(id="ev_other", kind=EventKind.inbound_message, party_id="b_other", text="cost it", created_at=NOW)
    allowed = allowed_enquiry_ids(store, ev, "buyer", None)  # the seed has one buyer: another buyer id stands in
    assert eid not in allowed
    block = check_enquiry_scope("cost_enquiry", {"enquiry_id": eid}, allowed, None, store)
    assert block is not None and block.guardrail == "G15"


@pytest.mark.parametrize("extracted, proposed, expected", [
    (date(2026, 12, 20), "2026-12-22", date(2026, 12, 20)),
    (date(2026, 12, 20), None, date(2026, 12, 20)),
    (None, "2026-12-22", None),
])
def test_extracted_deadline_controls_persisted_enquiry(store, extracted, proposed, expected):
    event = buyer_event()
    draft = EnquiryRead(product="MS brackets", qty=500, place="Pune", freight_payer="buyer",
                        buyer_price=D("120"), deadline_day=extracted.day if extracted else None,
                        deadline_month=extracted.month if extracted else None,
                        deadline_year=extracted.year if extracted else None)
    llm = FakeLLM([
        {"tool": "extract_enquiry", "input": {"text": event.text}},
        {"tool": "create_enquiry", "input": {**BASE, "deadline": proposed}},
    ], extractions={"EnquiryRead": [draft]})
    run = run_agent(event, store, llm, build_registry())
    assert run.status == "done"
    assert any(st.name == "extract_enquiry" and st.payload.get("ok") for st in store.steps_for(run.id))
    (enquiry,) = store.list_enquiries()
    assert enquiry.deadline == expected
    assert enquiry.buyer_id == "b_auto"


def test_extracted_deadlines_do_not_leak_between_buyer_runs(store):
    # Add a second buyer in the reference store; SqlStore has no party-insertion protocol method,
    # so its two runs use distinct enquiries for the seeded buyer.
    other = "b_auto"
    if hasattr(store, "parties"):
        from shared.models import Party, PartyType
        store.parties["b_other"] = Party(id="b_other", name="Other Buyer", type=PartyType.buyer,
                                          phone="910000000022")
        other = "b_other"
    for buyer, deadline, proposed in [
        ("b_auto", date(2026, 12, 20), "2026-12-22"),
        (other, None, "2026-12-24"),
    ]:
        event = AgentEvent(id="ev_" + buyer, kind=EventKind.inbound_message, party_id=buyer,
                           text="500 brackets Pune", created_at=NOW)
        draft = EnquiryRead(product="MS brackets", qty=500, place="Pune", freight_payer="buyer",
                            buyer_price=D("120"), deadline_day=deadline.day if deadline else None,
                            deadline_month=deadline.month if deadline else None,
                            deadline_year=deadline.year if deadline else None)
        llm = FakeLLM([
            {"tool": "extract_enquiry", "input": {"text": event.text}},
            {"tool": "create_enquiry", "input": {**BASE, "deadline": proposed}},
        ], extractions={"EnquiryRead": [draft]})
        run = run_agent(event, store, llm, build_registry())
        assert run.status == "done"
        assert any(st.name == "extract_enquiry" and st.payload.get("ok") for st in store.steps_for(run.id))
    enquiries = store.list_enquiries()
    assert len(enquiries) == 2
    assert {e.deadline for e in enquiries} == {date(2026, 12, 20), None}
    if other == "b_other":
        assert {e.buyer_id: e.deadline for e in enquiries} == {
            "b_auto": date(2026, 12, 20), "b_other": None}
