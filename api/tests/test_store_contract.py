"""T2.3 store contract: every AgentStore method behaves the same on InMemoryStore and SqlStore.

Every test runs twice (memory, sql). The sql store is a fresh temporary SQLite file seeded from
engine/seed/steel_brackets.json, the same data api.deps._seeded_store() loads into memory.
Only protocol methods are used.
"""
from __future__ import annotations

import json
import re
import threading
from datetime import date, datetime, timezone
from decimal import Decimal as D
from typing import ClassVar, Optional

import pytest

from api.deps import SEED, _seeded_store
from shared.models import (AgentRun, AgentStep, ApprovalRequest, ApprovalStatus, Basis, Channel, CostLine, Enquiry,
                           EnquiryResult,
                           FreightRate, Light, MemoryNote, Party, PricePoint, RawInput, Rate, Recipe, Settings,
                           StepType)

SEED_DATA = json.loads(SEED.read_text(encoding="utf-8"))


def _clean(row):
    return {k: v for k, v in row.items() if not k.startswith("_")}


@pytest.fixture(params=["memory", "sql"])
def store(request, tmp_path, monkeypatch):
    monkeypatch.delenv("OWNER_PHONE", raising=False)
    if request.param == "memory":
        yield _seeded_store()
        return
    from api.store_sql import SqlStore
    s = SqlStore(f"sqlite:///{(tmp_path / 'contract.db').as_posix()}", owner_phone="")
    s.seed()
    yield s
    s.close()


def put_raw(store, raw: RawInput) -> None:
    assert store.save_raw_input(raw) is None


def _rate(**kw) -> Rate:
    base = dict(party_id="s_sharma", material="MS angle", rate_per_kg_ex_gst=D("84.20"), basis=Basis.delivered,
                quoted_on=date(2026, 12, 3), valid_until=date(2026, 12, 10))
    return Rate(**{**base, **kw})


def _freight(**kw) -> FreightRate:
    base = dict(party_id="t_a", route_from="Mandi Gobindgarh", route_to="Ludhiana unit", trip_rate=D("1700"),
                capacity_kg=D("1000"), quoted_on=date(2026, 12, 3), valid_until=date(2026, 12, 31))
    return FreightRate(**{**base, **kw})


T0 = datetime(2026, 12, 7, 10, 0, 0)


# ---------------------------------------------------------------- parties and inputs
def test_get_party_returns_the_seeded_party(store):
    want = Party(**_clean(SEED_DATA["parties"][0]))
    assert store.get_party("s_sharma") == want
    assert store.get_party("nobody") is None


def test_get_party_keeps_unknown_values_unknown(store):
    t_a = store.get_party("t_a")
    assert t_a.distance_km is None and t_a.reliability is None
    assert store.get_party("s_sharma").distance_km == D("12")


def test_get_party_by_phone(store):
    assert store.get_party_by_phone("910000000011").id == "t_a"
    assert store.get_party_by_phone("919999999999") is None


def test_raw_inputs_round_trip_and_recent_messages_keep_insertion_order(store):
    raws = [RawInput(id=f"raw_x{i}", party_id="s_sharma" if i != 2 else "s_gupta", channel=Channel.text,
                     text=f"msg {i}", received_at=T0) for i in range(5)]
    raws.append(RawInput(id="raw_voice", party_id="s_sharma", channel=Channel.voice, text=None, media_id="m1",
                         received_at=datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)))
    for r in raws:
        put_raw(store, r)
    assert store.get_raw_input("raw_x3") == raws[3]
    assert store.get_raw_input("raw_voice") == raws[5]
    assert store.get_raw_input("raw_voice").received_at.tzinfo is not None
    assert store.get_raw_input("missing") is None
    assert [r.id for r in store.recent_messages("s_sharma")] == ["raw_x0", "raw_x1", "raw_x3", "raw_x4", "raw_voice"]
    assert [r.id for r in store.recent_messages("s_sharma", limit=2)] == ["raw_x4", "raw_voice"]
    assert [r.id for r in store.recent_messages("s_gupta")] == ["raw_x2"]
    assert store.recent_messages("t_c") == []


def test_recent_messages_for_unknown_sender(store):
    put_raw(store, RawInput(id="raw_anon", party_id=None, channel=Channel.simulate, text="hi", received_at=T0))
    assert [r.id for r in store.recent_messages(None)] == ["raw_anon"]


def test_save_raw_input_updates_in_place_and_keeps_its_position(store):
    for i in range(3):
        put_raw(store, RawInput(id=f"raw_u{i}", party_id="s_sharma", channel=Channel.voice, media_id=f"m{i}",
                                received_at=T0))
    later = store.get_raw_input("raw_u0").model_copy(update={"text": "transcript of m0"})
    put_raw(store, later)
    assert store.get_raw_input("raw_u0") == later
    assert [(r.id, r.text) for r in store.recent_messages("s_sharma")] == \
        [("raw_u0", "transcript of m0"), ("raw_u1", None), ("raw_u2", None)]


def test_a_returned_raw_input_saved_after_a_change_is_what_the_store_keeps(store):
    """The pattern read_tools._save_transcript uses: change the returned object, then save_raw_input it."""
    put_raw(store, RawInput(id="raw_v", party_id="s_sharma", channel=Channel.voice, media_id="m", received_at=T0))
    raw = store.get_raw_input("raw_v")
    raw.text = "MS angle 84"
    store.save_raw_input(raw)
    assert store.get_raw_input("raw_v").text == "MS angle 84"


def test_list_parties_in_seed_order(store):
    assert store.list_parties() == [Party(**_clean(p)) for p in SEED_DATA["parties"]]


# ---------------------------------------------------------------- rate book
def test_seeded_rates_have_the_same_ids_in_both_stores(store):
    assert [r.id for r in store.rates_for("MS angle")] == ["rate_1", "rate_2", "rate_3", "rate_4"]
    assert [f.id for f in store.freight_rates()] == ["rate_5", "rate_6"]
    assert store.get_rate("rate_1") == Rate(**_clean(SEED_DATA["rates"][0]), id="rate_1")


def test_add_rate_sets_the_id_on_the_object_and_returns_it(store):
    r = _rate()
    assert r.id is None
    rid = store.add_rate(r)
    assert rid == r.id and re.fullmatch(r"rate_\d+", rid)
    assert store.get_rate(rid) == r


def test_add_rate_keeps_an_explicit_id(store):
    assert store.add_rate(_rate(id="rate_voice_test")) == "rate_voice_test"
    assert store.get_rate("rate_voice_test").rate_per_kg_ex_gst == D("84.20")


def test_get_rate_returns_material_or_freight_with_the_right_type(store):
    rid = store.add_rate(_rate())
    fid = store.add_rate(_freight())
    assert isinstance(store.get_rate(rid), Rate)
    assert isinstance(store.get_rate(fid), FreightRate)
    assert store.get_rate(fid) == _freight(id=fid)
    assert store.get_rate("rate_404") is None


def test_rates_for_filters_by_owner_decision(store):
    awaiting = store.add_rate(_rate(rate_per_kg_ex_gst=D("83")))
    rejected = store.add_rate(_rate(rate_per_kg_ex_gst=D("82")))
    assert store.decide_rate(rejected, confirm=False) == "rejected"
    confirmed = ["rate_1", "rate_2", "rate_3", "rate_4"]
    assert [r.id for r in store.rates_for("MS angle")] == confirmed
    assert [r.id for r in store.rates_for("MS angle", include_unconfirmed=True)] == confirmed + [awaiting]
    assert [r.id for r in store.rates_for("MS angle", include_rejected=True)] == confirmed + [rejected]
    assert [r.id for r in store.rates_for("MS angle", include_unconfirmed=True, include_rejected=True)] == \
        confirmed + [awaiting, rejected]


def test_rates_for_is_case_insensitive_and_exact_otherwise(store):
    assert len(store.rates_for("ms ANGLE")) == 4
    assert store.rates_for("MS angle 40x40") == []
    assert store.rates_for("HR sheet") == []


def test_freight_rates_filter_by_owner_decision(store):
    awaiting = store.add_rate(_freight())
    rejected = store.add_rate(_freight(trip_rate=D("1600")))
    store.decide_rate(rejected, confirm=False)
    assert [f.id for f in store.freight_rates()] == ["rate_5", "rate_6"]
    assert [f.id for f in store.freight_rates(include_unconfirmed=True)] == ["rate_5", "rate_6", awaiting]
    assert [f.id for f in store.freight_rates(include_rejected=True)] == ["rate_5", "rate_6", rejected]


@pytest.mark.parametrize("make", [_rate, _freight], ids=["material", "freight"])
def test_decide_rate_outcomes(store, make):
    a = store.add_rate(make())
    assert store.decide_rate(a, confirm=True) == "confirmed"
    assert store.decide_rate(a, confirm=True) == "already_confirmed"
    assert store.decide_rate(a, confirm=False) == "conflict"
    got = store.get_rate(a)
    assert got.confirmed_by_owner and not got.rejected_by_owner

    b = store.add_rate(make())
    assert store.decide_rate(b, confirm=False) == "rejected"
    assert store.decide_rate(b, confirm=False) == "already_rejected"
    assert store.decide_rate(b, confirm=True) == "conflict"
    got = store.get_rate(b)
    assert got.rejected_by_owner and not got.confirmed_by_owner

    assert store.decide_rate("rate_404", confirm=True) == "not_found"
    assert store.decide_rate("rate_404", confirm=False) == "not_found"


def test_a_seeded_confirmed_rate_cannot_be_rejected(store):
    assert store.decide_rate("rate_1", confirm=False) == "conflict"
    assert store.get_rate("rate_1").confirmed_by_owner is True


def test_recipe_for_is_an_exact_lookup(store):
    assert store.recipe_for("steel bracket") == Recipe(**SEED_DATA["recipes"][0])
    assert store.recipe_for("Steel Bracket") is None
    assert store.recipe_for("gate hinge") is None


def test_settings_come_from_the_seed_with_no_owner_number(store):
    s = store.settings()
    assert s == Settings(**SEED_DATA["settings"])
    assert str(s.floor_pct) == "0.15" and s.owner_phone == ""


# ---------------------------------------------------------------- enquiries
def _enquiry(eid="enq_t1", **kw) -> Enquiry:
    base = dict(id=eid, buyer_id="b_auto", product="steel bracket", qty=500, place="Pune", freight_payer="seller",
                outbound_freight_per_piece=D("2.50"), buyer_price=D("118.00"), deadline=date(2026, 12, 20),
                created_at=T0)
    return Enquiry(**{**base, **kw})


def test_enquiry_round_trip(store):
    e = _enquiry()
    assert store.add_enquiry(e) == "enq_t1"
    assert store.get_enquiry("enq_t1") == e
    assert str(store.get_enquiry("enq_t1").buyer_price) == "118.00"
    assert store.get_enquiry("enq_none") is None


def test_enquiry_unknowns_stay_none(store):
    e = _enquiry("enq_t2", buyer_id=None, spec=None, deadline=None, place=None, outbound_freight_per_piece=None,
                 buyer_price=None)
    store.add_enquiry(e)
    assert store.get_enquiry("enq_t2") == e


def test_add_enquiry_again_replaces_it(store):
    store.add_enquiry(_enquiry(qty=500))
    store.add_enquiry(_enquiry(qty=800))
    assert store.get_enquiry("enq_t1").qty == 800


def _result(eid="enq_t1", **kw) -> EnquiryResult:
    base = dict(
        enquiry_id=eid, expected_cost=D("106.53"), worst_cost=D("109.8125"),
        breakdown=[CostLine(label="steel (Sharma, ₹84.20/kg delivered)", per_piece=D("67.36"), buffer_pct=D("0.03")),
                   CostLine(label="conversion", per_piece=D("32"))],
        best_supplier_id="s_sharma", best_transporter_id=None,
        price_points=[PricePoint(name="floor", price=D("126.29"), profit_per_piece=D("16.47"), margin_pct=D("0.1304"),
                                 light=Light.amber)],
        walk_away=D("126.29"), light_at_buyer_price=Light.red, reasons=["below floor"], options=["ask 130"],
        stale_rate_ids=["rate_3"], warnings=["terms not included"])
    return EnquiryResult(**{**base, **kw})


def test_result_round_trip_with_nested_values(store):
    store.add_enquiry(_enquiry())
    res = _result()
    store.save_result(res)
    got = store.get_result("enq_t1")
    assert got == res
    assert str(got.worst_cost) == "109.8125" and str(got.breakdown[0].per_piece) == "67.36"
    assert got.price_points[0].light is Light.amber
    assert store.get_result("enq_none") is None


def test_save_result_again_replaces_it_and_unknowns_stay_none(store):
    store.add_enquiry(_enquiry())
    store.save_result(_result())
    plain = _result(light_at_buyer_price=None, best_supplier_id=None, reasons=[], options=[], stale_rate_ids=[],
                    warnings=[], price_points=[])
    store.save_result(plain)
    assert store.get_result("enq_t1") == plain


# ---------------------------------------------------------------- memory
def test_notes_for_returns_a_partys_notes_in_order(store):
    n1 = MemoryNote(id="note_a", party_id="s_sharma", text="Quotes GST extra unless asked", created_at=T0)
    n2 = MemoryNote(id="note_b", party_id="s_gupta", text="Slow on weekends", source_run_id="run_9", created_at=T0)
    n3 = MemoryNote(id="note_c", party_id="s_sharma", text="Firm only in writing", created_at=T0)
    for n in (n1, n2, n3):
        assert store.add_note(n) is None
    assert store.notes_for("s_sharma") == [n1, n3]
    assert store.notes_for("s_gupta") == [n2]
    assert store.notes_for("t_c") == []


# ---------------------------------------------------------------- trace, approvals, outbox, ids
def test_trace_and_approval_writes_return_what_the_protocol_says(store):
    run = AgentRun(id="run_t1", event_id="evt_t1", status="running", started_at=T0)
    assert store.save_run(run) is None
    run.status, run.steps, run.ended_at, run.final_text = "done", 2, T0, "ok"
    assert store.save_run(run) is None
    assert store.add_step(AgentStep(run_id="run_t1", idx=0, type=StepType.tool_call, name="extract_quote",
                                    summary="read", payload={"input": {"raw_input_id": "raw_1"}}, at=T0)) is None
    a = ApprovalRequest(id="appr_t1", run_id="run_t1", action="send_quote",
                        args={"enquiry_id": "enq_t1", "price_per_piece": "126.29"}, preview_text="Quote",
                        to_party_id="b_auto", created_at=T0)
    assert store.add_approval(a) == "appr_t1"
    assert store.outbox_owner("New quote from Sharma", "run_t1") is None


def test_new_id_matches_inmemory_numbering_on_a_fresh_seeded_store(store):
    # the seed used rate_1..rate_6, so both stores continue at 7 with one shared counter
    assert store.new_id("run") == "run_7"
    assert store.new_id("appr") == "appr_8"


def test_new_id_is_unique(store):
    ids = [store.new_id(p) for p in ("evt", "run", "appr", "enq", "note") * 20]
    assert len(set(ids)) == len(ids)
    assert all(re.fullmatch(r"[a-z]+_\d+", i) for i in ids)


# ---------------------------------------------------------------- T2.3 Phase B: the nine new methods
def test_add_rate_refuses_a_rate_that_is_both_confirmed_and_rejected(store):
    bad = Rate.model_construct(**{**_rate().model_dump(), "confirmed_by_owner": True, "rejected_by_owner": True})
    with pytest.raises(ValueError):
        store.add_rate(bad)
    bad_f = FreightRate.model_construct(**{**_freight().model_dump(), "confirmed_by_owner": True,
                                          "rejected_by_owner": True})
    with pytest.raises(ValueError):
        store.add_rate(bad_f)
    assert bad.id is None and bad_f.id is None
    assert len(store.rates_for("MS angle", True, True)) == 4 and len(store.freight_rates(True, True)) == 2


def _run(rid, minute, status="done"):
    return AgentRun(id=rid, event_id=f"evt_{rid}", status=status, started_at=T0.replace(minute=minute))


def test_list_runs_newest_first_and_save_run_replaces(store):
    for rid, minute in (("run_a", 5), ("run_b", 9), ("run_c", 1), ("run_d", 9)):
        store.save_run(_run(rid, minute, "running"))
    store.save_run(_run("run_a", 5, "done").model_copy(update={"final_text": "ok", "steps": 2}))
    assert [r.id for r in store.list_runs()] == ["run_b", "run_d", "run_a", "run_c"]  # equal times: saved order
    (a,) = [r for r in store.list_runs() if r.id == "run_a"]
    assert (a.status, a.final_text, a.steps) == ("done", "ok", 2)


def test_steps_for_returns_one_runs_steps_in_order(store):
    steps = [AgentStep(run_id=rid, idx=i, type=StepType.tool_call, name="t", summary=f"{rid}-{i}",
                       payload={"input": {"i": i}}, at=T0) for i, rid in enumerate(["run_a", "run_b", "run_a"])]
    for st in steps:
        store.add_step(st)
    assert store.steps_for("run_a") == [steps[0], steps[2]]
    assert store.steps_for("run_b") == [steps[1]]
    assert store.steps_for("run_none") == []


def test_owner_messages_are_the_last_n_oldest_first(store):
    assert store.owner_messages() == []
    for i in range(60):
        store.outbox_owner(f"m{i}", f"run_{i % 3}")
    assert store.owner_messages() == [f"m{i}" for i in range(10, 60)]
    assert store.owner_messages(limit=3) == ["m57", "m58", "m59"]
    assert store.owner_messages(limit=100) == [f"m{i}" for i in range(60)]
    assert store.owner_messages(limit=0) == []


def _approval(aid, **kw):
    base = dict(id=aid, run_id="run_x", action="request_rates", args={"material": "MS angle"},
                preview_text=f"Namaste ji ({aid})", to_party_id="s_sharma", created_at=T0)
    return ApprovalRequest(**{**base, **kw})


def test_get_and_list_approvals(store):
    for aid in ("appr_a", "appr_b", "appr_c"):
        store.add_approval(_approval(aid))
    with pytest.raises(ValueError):
        store.add_approval(_approval("appr_b", preview_text="replaced"))  # insert-only: never replaced
    assert store.get_approval("appr_b") == _approval("appr_b")
    assert store.get_approval("appr_none") is None
    assert [a.id for a in store.list_approvals()] == ["appr_a", "appr_b", "appr_c"]  # oldest first
    store.decide_approval("appr_a", ApprovalStatus.approved, by="owner_dashboard")
    store.decide_approval("appr_c", ApprovalStatus.rejected, by="owner_whatsapp")
    assert [a.id for a in store.list_approvals("pending")] == ["appr_b"]
    assert [a.id for a in store.list_approvals("approved")] == ["appr_a"]
    assert [a.id for a in store.list_approvals(ApprovalStatus.rejected)] == ["appr_c"]
    assert store.list_approvals("expired") == [] and store.list_approvals("nonsense") == []
    assert [a.id for a in store.list_approvals(None)] == ["appr_a", "appr_b", "appr_c"]


def test_a_duplicate_pending_approval_cannot_change_its_message(store):
    original = _approval("appr_p")
    assert store.add_approval(original) == "appr_p"
    for change in ({"preview_text": "Namaste ji. New price Rs 99."}, {"to_party_id": "s_gupta"},
                   {"args": {"material": "HR sheet"}}, {"action": "send_message"}):
        with pytest.raises(ValueError):
            store.add_approval(_approval("appr_p", **change))
    assert store.get_approval("appr_p") == original
    assert [a.id for a in store.list_approvals()] == ["appr_p"]


@pytest.mark.parametrize("status", [ApprovalStatus.approved, ApprovalStatus.rejected])
def test_a_duplicate_cannot_reset_a_decided_approval(store, status):
    store.add_approval(_approval("appr_q"))
    decided = store.decide_approval("appr_q", status, by="owner_dashboard", note="done")
    with pytest.raises(ValueError):
        store.add_approval(_approval("appr_q"))  # pending again, same text: still refused
    assert store.get_approval("appr_q") == decided
    assert store.decide_approval("appr_q", ApprovalStatus.approved, by="owner_whatsapp") is None
    assert store.list_approvals("pending") == []


def test_concurrent_creation_with_one_id_has_one_winner(store):
    barrier, won, refused = threading.Barrier(8), [], []

    def go(i):
        barrier.wait()
        try:
            store.add_approval(_approval("appr_same", preview_text=f"Namaste ji, version {i}"))
            won.append(i)
        except ValueError:
            refused.append(i)
    threads = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(won) == 1 and len(refused) == 7
    assert store.get_approval("appr_same").preview_text == f"Namaste ji, version {won[0]}"
    assert [a.id for a in store.list_approvals()] == ["appr_same"]


def test_changing_a_supplied_or_returned_approval_does_not_change_the_stored_one(store):
    supplied = _approval("appr_m", args={"material": "MS angle", "nested": {"qty": "2 tonne"}})
    store.add_approval(supplied)
    want = _approval("appr_m", args={"material": "MS angle", "nested": {"qty": "2 tonne"}})
    supplied.preview_text, supplied.to_party_id = "Changed after saving", "s_gupta"
    supplied.args["material"], supplied.args["nested"]["qty"] = "HR sheet", "9 tonne"
    supplied.status = ApprovalStatus.approved
    assert store.get_approval("appr_m") == want
    got = store.get_approval("appr_m")
    got.preview_text, got.args["nested"]["qty"], got.status = "Changed copy", "1 tonne", ApprovalStatus.rejected
    (listed,) = store.list_approvals("pending")
    listed.preview_text, listed.args["material"] = "Changed list item", "HR sheet"
    assert store.get_approval("appr_m") == want
    decided = store.decide_approval("appr_m", ApprovalStatus.approved, by="owner_dashboard")
    decided.preview_text, decided.to_party_id, decided.args["material"] = "Changed decision", "s_far", "x"
    after = store.get_approval("appr_m")
    assert (after.preview_text, after.to_party_id, after.args) == (want.preview_text, want.to_party_id, want.args)
    assert after.status == ApprovalStatus.approved


@pytest.mark.parametrize("status", [ApprovalStatus.approved, ApprovalStatus.rejected])
def test_decide_approval_moves_a_pending_approval_once(store, status):
    store.add_approval(_approval("appr_d"))
    won = store.decide_approval("appr_d", status, by="owner_dashboard", note="looks right")
    assert won.status == status and won.decided_by == "owner_dashboard" and won.owner_note == "looks right"
    assert isinstance(won.decided_at, datetime)
    assert store.get_approval("appr_d") == won
    other = ApprovalStatus.rejected if status == ApprovalStatus.approved else ApprovalStatus.approved
    assert store.decide_approval("appr_d", status, by="owner_whatsapp") is None
    assert store.decide_approval("appr_d", other, by="owner_whatsapp") is None
    assert store.get_approval("appr_d") == won  # the first decision stands, all four fields
    assert store.decide_approval("appr_none", status, by="owner_dashboard") is None


def test_decide_approval_note_is_optional_and_only_pending_moves(store):
    store.add_approval(_approval("appr_e"))
    store.add_approval(_approval("appr_x", status=ApprovalStatus.expired))
    assert store.decide_approval("appr_e", ApprovalStatus.approved, by="owner_dashboard").owner_note is None
    assert store.decide_approval("appr_x", ApprovalStatus.approved, by="owner_dashboard") is None
    assert store.get_approval("appr_x").status == ApprovalStatus.expired


@pytest.mark.parametrize("bad", [ApprovalStatus.pending, ApprovalStatus.expired, "pending", "done"])
def test_decide_approval_targets_only_approved_or_rejected(store, bad):
    store.add_approval(_approval("appr_f"))
    with pytest.raises(ValueError):
        store.decide_approval("appr_f", bad, by="owner_dashboard")
    assert store.get_approval("appr_f").status == ApprovalStatus.pending


def test_concurrent_decide_approval_has_exactly_one_winner(store):
    for round_ in range(5):
        aid = f"appr_r{round_}"
        store.add_approval(_approval(aid))
        barrier, won = threading.Barrier(8), []

        def go(i):
            barrier.wait()
            st = ApprovalStatus.approved if i % 2 else ApprovalStatus.rejected
            if store.decide_approval(aid, st, by=f"t{i}") is not None:
                won.append((i, st))
        threads = [threading.Thread(target=go, args=(i,)) for i in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert len(won) == 1
        final = store.get_approval(aid)
        assert (final.status, final.decided_by) == (won[0][1], f"t{won[0][0]}")


class _SlowApproval(ApprovalRequest):
    """InMemoryStore only: the first read of `status` in each thread waits (after reading) for the other thread,
    so two decide_approval calls both see "pending" unless the check and the change happen under one lock."""
    barrier: ClassVar[Optional[threading.Barrier]] = None  # a class attribute, not a model field

    def __getattribute__(self, name):
        value = super().__getattribute__(name)
        if name == "status" and _SlowApproval.barrier is not None:
            seen = object.__getattribute__(self, "__dict__").setdefault("_readers", set())
            if threading.get_ident() not in seen:
                seen.add(threading.get_ident())
                try:
                    _SlowApproval.barrier.wait()
                except threading.BrokenBarrierError:
                    pass
        return value


@pytest.mark.parametrize("statuses", [(ApprovalStatus.approved, ApprovalStatus.approved),
                                      (ApprovalStatus.approved, ApprovalStatus.rejected)])
def test_inmemory_decide_approval_checks_and_changes_under_one_lock(statuses):
    from agent.store import InMemoryStore
    s = InMemoryStore()
    _SlowApproval.barrier = None
    s.add_approval(_SlowApproval.model_construct(**_approval("appr_s").model_dump()))
    _SlowApproval.barrier = threading.Barrier(2, timeout=0.5)
    out = [None, None]
    threads = [threading.Thread(target=lambda i=i, st=st: out.__setitem__(i, s.decide_approval("appr_s", st, f"t{i}")))
               for i, st in enumerate(statuses)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    won = [(i, o) for i, o in enumerate(out) if o is not None]
    assert len(won) == 1, out
    assert s.get_approval("appr_s").decided_by == f"t{won[0][0]}"


OWNER = "910000000099"  # fake demo number


@pytest.fixture(params=["memory", "sql"])
def owned(request, tmp_path, monkeypatch):
    """A seeded store whose configured owner number is OWNER (memory: OWNER_PHONE env; sql: constructor)."""
    monkeypatch.setenv("OWNER_PHONE", OWNER)
    if request.param == "memory":
        yield _seeded_store()
        return
    from api.store_sql import SqlStore
    s = SqlStore(f"sqlite:///{(tmp_path / 'owned.db').as_posix()}", owner_phone=OWNER)
    s.seed()
    yield s
    s.close()


@pytest.mark.parametrize("sent_owner", ["919999999999", "", "******0099"])
def test_save_settings_persists_business_values_and_never_the_owner_number(owned, sent_owner):
    assert owned.settings().owner_phone == OWNER
    new = Settings(**{**SEED_DATA["settings"], "floor_pct": "0.16", "target_pct": "0.21"}, owner_phone=sent_owner)
    assert owned.save_settings(new) is None
    got = owned.settings()
    assert str(got.floor_pct) == "0.16" and str(got.target_pct) == "0.21"
    assert got.owner_phone == OWNER
    assert got == new.model_copy(update={"owner_phone": OWNER})
