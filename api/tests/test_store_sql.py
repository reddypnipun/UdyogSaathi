"""T2.3 SqlStore-only guarantees: persistence across reopen, exact values, seeding, ids, atomic decisions,
rollback, and offline PostgreSQL checks. Temporary SQLite files only; nothing here connects to a server."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateTable

import api.store_sql as sq
from api.store_sql import SqlStore
from shared.models import (AgentRun, AgentStep, ApprovalRequest, ApprovalStatus, Basis, Channel, Enquiry,
                           FreightRate, MemoryNote, RawInput, Rate, Settings, StepType)

ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 12, 7, 10, 0, 0, 123456)


@pytest.fixture
def url(tmp_path):
    return f"sqlite:///{(tmp_path / 'store.db').as_posix()}"


@pytest.fixture
def open_store(url):
    opened = []

    def _open(**kw):
        s = SqlStore(url, **kw)
        opened.append(s)
        return s
    yield _open
    for s in opened:
        s.close()


def _rate(**kw) -> Rate:
    base = dict(party_id="s_sharma", material="MS angle", rate_per_kg_ex_gst=D("84.20"), basis=Basis.delivered,
                quoted_on=date(2026, 12, 3), valid_until=date(2026, 12, 10))
    return Rate(**{**base, **kw})


def _freight(**kw) -> FreightRate:
    base = dict(party_id="t_a", route_from="Mandi Gobindgarh", route_to="Ludhiana unit", trip_rate=D("1700"),
                capacity_kg=D("1000"), quoted_on=date(2026, 12, 3), valid_until=date(2026, 12, 31))
    return FreightRate(**{**base, **kw})


def _rows(store, table, order="seq"):
    t = sq.metadata.tables[table]
    with store.engine.connect() as c:
        q = select(t)
        if order in t.c:
            q = q.order_by(t.c[order])
        return [dict(r._mapping) for r in c.execute(q)]


def _count(store, table):
    with store.engine.connect() as c:
        return c.execute(select(func.count()).select_from(sq.metadata.tables[table])).scalar_one()


# ---------------------------------------------------------------- persistence
def test_everything_survives_close_and_reopen(open_store):
    s = open_store()
    s.seed()
    awaiting = s.add_rate(_rate(rate_per_kg_ex_gst=D("83.10")))
    rejected = s.add_rate(_freight())
    assert s.decide_rate(rejected, confirm=False) == "rejected"
    e = Enquiry(id=s.new_id("enq"), buyer_id="b_auto", product="steel bracket", qty=500, created_at=T0)
    s.add_enquiry(e)
    note = MemoryNote(id="note_1x", party_id="s_sharma", text="GST extra", created_at=T0)
    s.add_note(note)
    s.save_raw_input(RawInput(id="raw_p", party_id="s_sharma", channel=Channel.text, text="84 rs", received_at=T0))
    last = s.new_id("run")
    s.close()

    s2 = open_store()
    assert s2.get_rate(awaiting).rate_per_kg_ex_gst == D("83.10")
    assert s2.get_rate(rejected).rejected_by_owner is True
    assert s2.decide_rate(rejected, confirm=True) == "conflict"
    assert rejected not in [f.id for f in s2.freight_rates(include_unconfirmed=True)]
    assert s2.get_enquiry(e.id) == e
    assert s2.notes_for("s_sharma") == [note]
    assert s2.get_raw_input("raw_p").text == "84 rs"
    assert s2.settings().floor_pct == D("0.15")
    assert int(s2.new_id("run").split("_")[1]) == int(last.split("_")[1]) + 1


def test_returned_objects_are_copies_not_live_records(open_store):
    """Unlike InMemoryStore, changing a returned object does not change the database (Phase B moves the callers
    that relied on that onto store methods)."""
    s = open_store()
    rid = s.add_rate(_rate())
    got = s.get_rate(rid)
    got.confirmed_by_owner = True
    assert s.get_rate(rid).confirmed_by_owner is False


def test_no_connection_is_left_checked_out_between_calls(open_store):
    s = open_store()
    s.seed()
    s.add_rate(_rate())
    s.rates_for("MS angle")
    s.decide_rate("rate_1", confirm=True)
    s.new_id("x")
    assert s.engine.pool.checkedout() == 0


# ---------------------------------------------------------------- exact values
@pytest.mark.parametrize("value", ["84.20", "0.15", "0.000000000000000000001", "-3.50", "0",
                                   "123456789012345678901234567890.123456789012", "1E+2", "109.8125"])
def test_decimals_round_trip_exactly(open_store, value):
    s = open_store()
    rid = s.add_rate(_rate(rate_per_kg_ex_gst=D(value), gst_pct=D("18.00"), freight_per_kg=None))
    got = s.get_rate(rid)
    assert got.rate_per_kg_ex_gst.as_tuple() == D(value).as_tuple()  # same sign, digits and exponent
    assert str(got.rate_per_kg_ex_gst) == str(D(value))
    assert str(got.gst_pct) == "18.00"
    assert got.freight_per_kg is None  # unknown stays unknown, never 0


def test_sqlite_keeps_decimals_as_text_not_floating_point(open_store):
    s = open_store()
    s.add_rate(_rate(rate_per_kg_ex_gst=D("0.1000000000000000055511151231257827")))
    with s.engine.connect() as c:
        kind, val = c.execute(text("SELECT typeof(rate_per_kg_ex_gst), rate_per_kg_ex_gst FROM rates")).one()
    assert kind == "text" and val == "0.1000000000000000055511151231257827"


def test_dates_and_timestamps_round_trip_exactly(open_store):
    s = open_store()
    aware = datetime(2026, 12, 1, 20, 0, 0, 5, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    s.save_raw_input(RawInput(id="raw_tz", party_id=None, channel=Channel.voice, received_at=aware))
    s.save_raw_input(RawInput(id="raw_naive", party_id=None, channel=Channel.voice, received_at=T0))
    assert s.get_raw_input("raw_tz").received_at == aware
    assert s.get_raw_input("raw_tz").received_at.utcoffset() == timedelta(hours=5, minutes=30)
    assert s.get_raw_input("raw_naive").received_at == T0
    assert s.get_raw_input("raw_naive").received_at.tzinfo is None
    assert s.get_raw_input("raw_naive").text is None and s.get_raw_input("raw_naive").media_url is None
    rid = s.add_rate(_rate(quoted_on=date(2026, 2, 28), valid_until=date(2026, 3, 1)))
    assert s.get_rate(rid).valid_until == date(2026, 3, 1)


def test_json_args_and_payloads_round_trip_unchanged(open_store):
    s = open_store()
    args = {"enquiry_id": "enq_1", "price_per_piece": "126.29", "nested": {"z": 1, "a": [1.5, None, True, "₹"]}}
    s.add_approval(ApprovalRequest(id="appr_j", run_id="run_1", action="send_quote", args=args,
                                   preview_text="Quote ₹126.29", created_at=T0))
    payload = {"input": {"raw_input_id": "raw_1"}, "big": 2 ** 70}
    s.add_step(AgentStep(run_id="run_1", idx=0, type=StepType.tool_call, summary="x", payload=payload, at=T0))
    row = _rows(s, "approvals")[0]
    assert row["args"] == args and list(row["args"]["nested"]) == ["z", "a"]
    assert _rows(s, "agent_steps")[0]["payload"] == payload


def test_non_json_payload_is_refused_not_silently_converted(open_store):
    s = open_store()
    with pytest.raises(TypeError):
        s.add_step(AgentStep(run_id="run_1", idx=0, type=StepType.llm, summary="x", payload={"p": D("1.10")}, at=T0))
    assert _count(s, "agent_steps") == 0


# ---------------------------------------------------------------- write-only methods (checked in the tables)
def test_save_run_replaces_the_run_and_steps_and_outbox_keep_order(open_store):
    s = open_store()
    run = AgentRun(id="run_1", event_id="evt_1", status="running", started_at=T0)
    s.save_run(run)
    run.status, run.steps, run.input_tokens, run.ended_at, run.final_text = "done", 3, 1200, T0, "sent"
    s.save_run(run)
    rows = _rows(s, "agent_runs")
    assert len(rows) == 1
    assert AgentRun.model_validate({k: v for k, v in rows[0].items() if k != "seq"}) == run
    for i in (0, 1, 2):
        s.add_step(AgentStep(run_id="run_1", idx=i, type=StepType.llm, summary=f"s{i}", at=T0))
    assert [r["summary"] for r in _rows(s, "agent_steps")] == ["s0", "s1", "s2"]
    s.outbox_owner("one", "run_1")
    s.outbox_owner("two", "run_2")
    assert [(r["text"], r["run_id"]) for r in _rows(s, "owner_outbox")] == [("one", "run_1"), ("two", "run_2")]


def test_add_approval_is_insert_only_and_a_duplicate_rolls_back(open_store):
    s = open_store()
    a = ApprovalRequest(id="appr_1", run_id="run_1", action="send_message", args={}, preview_text="hi",
                        created_at=T0)
    s.add_approval(a)
    s.add_approval(ApprovalRequest(id="appr_2", run_id="run_1", action="send_message", args={}, preview_text="b",
                                   created_at=T0))
    before = _rows(s, "approvals")
    with pytest.raises(ValueError):
        s.add_approval(a.model_copy(update={"preview_text": "hello", "to_party_id": "s_gupta"}))
    assert _rows(s, "approvals") == before  # rows, order and every column unchanged
    assert [(r["id"], r["preview_text"]) for r in before] == [("appr_1", "hi"), ("appr_2", "b")]
    assert s.new_id("x") == "x_3"  # nothing else in the failed transaction stayed either
    s.add_approval(ApprovalRequest(id="appr_9", run_id="run_1", action="send_message", args={}, preview_text="c",
                                   created_at=T0))  # the store still works after the refused insert
    assert [r["id"] for r in _rows(s, "approvals")] == ["appr_1", "appr_2", "appr_9"]


# ---------------------------------------------------------------- owner number
def test_owner_phone_comes_from_the_constructor_and_is_never_stored(open_store):
    s = open_store(owner_phone="910000000099")
    s.seed()
    assert s.settings().owner_phone == "910000000099"
    assert "owner_phone" not in sq.metadata.tables["settings"].c
    assert open_store().settings().owner_phone == ""


def test_settings_default_when_never_seeded(open_store):
    from shared.models import Settings
    assert open_store().settings() == Settings()


# ---------------------------------------------------------------- seed
def _seed_counts(s):
    return {t: _count(s, t) for t in ("parties", "rates", "freight_rates", "recipes", "settings")}


def test_seed_is_idempotent(open_store):
    s = open_store()
    s.seed()
    first = _seed_counts(s)
    assert first == {"parties": 9, "rates": 4, "freight_rates": 2, "recipes": 1, "settings": 1}
    s.seed()
    open_store().seed()
    assert _seed_counts(s) == first
    assert [r.id for r in s.rates_for("MS angle")] == ["rate_1", "rate_2", "rate_3", "rate_4"]


def test_seed_keeps_existing_records_and_owner_decisions(open_store):
    s = open_store()
    with s.engine.begin() as c:  # records already in the database before the first seed
        c.execute(sq.metadata.tables["parties"].insert().values(
            id="s_sharma", name="Sharma Steel (edited)", type="supplier", phone="910000000001", is_new=False))
        c.execute(sq.metadata.tables["settings"].insert().values(
            id=1, floor_pct="0.18", cushion_pct="0.02", target_pct="0.22", stretch_pct="0.30",
            buffer_volatile="0.03", buffer_verbal_freight="0.05", draft_wastage="0.05", cost_of_money="0.18"))
    own = s.add_rate(_rate())
    s.decide_rate(own, confirm=False)
    s.seed()
    assert s.get_party("s_sharma").name == "Sharma Steel (edited)"
    assert s.get_party("s_gupta").name == "Gupta Metals"
    assert s.settings().floor_pct == D("0.18")
    assert s.get_rate(own).rejected_by_owner is True
    s.seed()
    assert s.get_rate(own).rejected_by_owner is True and _count(s, "rates") == 5


def test_two_store_instances_seeding_at_once_seed_once(open_store):
    stores = [open_store() for _ in range(4)]
    barrier = threading.Barrier(len(stores))
    errors = []

    def go(st):
        try:
            barrier.wait()
            st.seed()
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=go, args=(st,)) for st in stores]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    assert _seed_counts(stores[0]) == {"parties": 9, "rates": 4, "freight_rates": 2, "recipes": 1, "settings": 1}
    assert [f.id for f in stores[0].freight_rates()] == ["rate_5", "rate_6"]


def test_a_failed_seed_rolls_back_completely(open_store, monkeypatch):
    s = open_store()

    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(SqlStore, "_seed_freight", boom)
    with pytest.raises(RuntimeError):
        s.seed()
    assert _seed_counts(s) == {"parties": 0, "rates": 0, "freight_rates": 0, "recipes": 0, "settings": 0}
    assert _count(s, "meta") == 0
    monkeypatch.undo()
    s.seed()
    assert [r.id for r in s.rates_for("MS angle")] == ["rate_1", "rate_2", "rate_3", "rate_4"]
    assert [f.id for f in s.freight_rates()] == ["rate_5", "rate_6"]


# ---------------------------------------------------------------- ids
def test_generated_ids_never_collide_with_explicit_ids(open_store):
    s = open_store()
    s.add_enquiry(Enquiry(id="enq_50", buyer_id=None, product="p", qty=1, created_at=T0))
    assert s.new_id("enq") == "enq_51"
    s.add_approval(ApprovalRequest(id="appr_120", run_id="run_x", action="send_message", args={}, preview_text="p",
                                   created_at=T0))
    s.add_rate(_rate(id="rate_voice_test"))  # not numbered: no effect
    s.add_note(MemoryNote(id="note_7", party_id="s_new", text="t", created_at=T0))  # lower: no effect
    assert s.new_id("run") == "run_121"
    s.close()
    assert open_store().new_id("x") == "x_122"


def test_a_rate_id_names_exactly_one_rate(open_store):
    s = open_store()
    s.add_rate(_rate(id="rate_dup"))
    with pytest.raises(ValueError):
        s.add_rate(_freight(id="rate_dup"))
    with pytest.raises(ValueError):
        s.add_rate(_rate(id="rate_dup", rate_per_kg_ex_gst=D("1")))
    assert isinstance(s.get_rate("rate_dup"), Rate) and s.get_rate("rate_dup").rate_per_kg_ex_gst == D("84.20")
    assert _count(s, "freight_rates") == 0 and _count(s, "rates") == 1


def test_a_failed_add_rate_changes_nothing(open_store, monkeypatch):
    s = open_store()

    def boom(*a, **k):
        raise RuntimeError("insert failed")
    monkeypatch.setattr(sq, "_rate_values", boom)
    r = _rate()
    with pytest.raises(RuntimeError):
        s.add_rate(r)
    assert r.id is None
    assert _count(s, "rates") == 0 and _count(s, "rate_ids") == 0
    monkeypatch.undo()
    assert s.new_id("x") == "x_1"


def test_new_id_is_unique_across_independent_store_instances(open_store):
    stores = [open_store() for _ in range(4)]
    barrier = threading.Barrier(len(stores))
    out: list[str] = []
    lock = threading.Lock()

    def go(st):
        barrier.wait()
        got = [st.new_id("t") for _ in range(40)]
        with lock:
            out.extend(got)
    threads = [threading.Thread(target=go, args=(st,)) for st in stores]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(int(i.split("_")[1]) for i in out) == list(range(1, 161))


def test_new_id_is_unique_across_processes(open_store, url):
    s = open_store()  # creates the schema first
    code = ("import sys; from api.store_sql import SqlStore; s = SqlStore(sys.argv[1]); "
            "print(' '.join(s.new_id('p') for _ in range(30))); s.close()")
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    procs = [subprocess.Popen([sys.executable, "-c", code, url], cwd=ROOT, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) for _ in range(2)]
    mine = [s.new_id("p") for _ in range(30)]
    outs = []
    for p in procs:
        o, e = p.communicate(timeout=120)
        assert p.returncode == 0, e
        outs += o.split()
    every = mine + outs
    assert len(every) == 90 and len(set(every)) == 90


def test_concurrent_add_rate_from_independent_instances_gets_distinct_ids(open_store):
    stores = [open_store() for _ in range(4)]
    barrier = threading.Barrier(len(stores))
    ids: list[str] = []
    lock = threading.Lock()

    def go(st):
        barrier.wait()
        got = [st.add_rate(_rate() if i % 2 else _freight()) for i in range(10)]
        with lock:
            ids.extend(got)
    threads = [threading.Thread(target=go, args=(st,)) for st in stores]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(set(ids)) == 40
    assert all(stores[0].get_rate(i) is not None for i in ids)


# ---------------------------------------------------------------- atomic decisions
@pytest.mark.parametrize("make", [_rate, _freight], ids=["material", "freight"])
def test_concurrent_decisions_from_independent_instances_have_one_winner(open_store, make):
    stores = [open_store() for _ in range(6)]
    for round_ in range(5):
        rid = stores[0].add_rate(make())
        barrier = threading.Barrier(len(stores))
        results: dict[int, str] = {}

        def go(i, st):
            barrier.wait()
            results[i] = st.decide_rate(rid, confirm=(i % 2 == 0))
        threads = [threading.Thread(target=go, args=(i, st)) for i, st in enumerate(stores)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        winners = [r for r in results.values() if r in ("confirmed", "rejected")]
        assert len(winners) == 1, results
        won_confirm = winners[0] == "confirmed"
        for i, r in results.items():
            if r in ("confirmed", "rejected"):
                continue
            same = (i % 2 == 0) == won_confirm
            assert r == (("already_confirmed" if won_confirm else "already_rejected") if same else "conflict"), results
        final = stores[-1].get_rate(rid)
        assert (final.confirmed_by_owner, final.rejected_by_owner) == (won_confirm, not won_confirm)


def test_a_decision_is_committed_before_decide_rate_returns(open_store):
    a, b = open_store(), open_store()
    rid = a.add_rate(_rate())
    assert a.decide_rate(rid, confirm=False) == "rejected"
    assert b.get_rate(rid).rejected_by_owner is True
    assert b.decide_rate(rid, confirm=False) == "already_rejected"


# ---------------------------------------------------------------- configuration and PostgreSQL (offline only)
@pytest.mark.parametrize("given, driver", [
    ("postgres://u:pw@db.example:5432/app", "postgresql+psycopg"),
    ("postgresql://u:pw@db.example:5432/app", "postgresql+psycopg"),
    ("postgresql+psycopg://u:pw@db.example:5432/app", "postgresql+psycopg"),
    ("sqlite:///./x.db", "sqlite"),
])
def test_database_urls_are_normalised(given, driver):
    assert sq.normalise_url(given).drivername == driver


def test_a_bad_database_url_fails_loudly():
    with pytest.raises(Exception):
        SqlStore("notadb://nowhere")


def test_postgres_schema_compiles_with_exact_numeric_and_json():
    pg = postgresql.dialect()
    ddl = {name: str(CreateTable(t).compile(dialect=pg)) for name, t in sq.metadata.tables.items()}
    assert "rate_per_kg_ex_gst NUMERIC NOT NULL" in ddl["rates"]
    assert "NUMERIC(" not in "".join(ddl.values())  # unconstrained: keeps every digit and the scale
    assert "args JSON NOT NULL" in ddl["approvals"]
    assert "FLOAT" not in "".join(ddl.values()).upper() and "REAL" not in "".join(ddl.values()).upper()
    dec = sq.ExactDecimal()
    assert dec.process_bind_param(D("84.20"), pg) == D("84.20")
    assert dec.process_result_value(D("84.20"), pg) == D("84.20")


def test_postgres_conditional_decision_compiles_to_one_guarded_update():
    stmt = sq.decide_statement(sq.metadata.tables["rates"], "rate_1", confirm=False)
    sql = str(stmt.compile(dialect=postgresql.dialect()))
    assert sql.startswith("UPDATE rates SET")
    assert "rejected_by_owner" in sql and "NOT rates.confirmed_by_owner" in sql and "NOT rates.rejected_by_owner" in sql


# ================================================================ Phase B: database rate invariant (CHECK)
@pytest.mark.parametrize("table, make", [("rates", _rate), ("freight_rates", _freight)])
def test_the_database_refuses_a_rate_both_confirmed_and_rejected(open_store, table, make):
    s = open_store()
    rid = s.add_rate(make(confirmed_by_owner=True))
    t = sq.metadata.tables[table]
    with pytest.raises(IntegrityError):
        with s.engine.begin() as c:  # a direct write that bypasses the store and the models
            c.execute(update(t).where(t.c.id == rid).values(rejected_by_owner=True))
    with pytest.raises(IntegrityError):
        with s.engine.begin() as c:
            values = {k: v for k, v in _rows(s, table)[0].items() if k != "seq"}
            c.execute(t.insert().values(**{**values, "id": "rate_bad", "rejected_by_owner": True}))
    got = s.get_rate(rid)  # rolled back: the row is as it was, the bad insert is not there
    assert (got.confirmed_by_owner, got.rejected_by_owner) == (True, False)
    assert s.get_rate("rate_bad") is None and _count(s, table) == 1


@pytest.mark.parametrize("make", [_rate, _freight], ids=["material", "freight"])
def test_an_invalid_rate_model_cannot_reach_the_database(open_store, make):
    s = open_store()
    bad = type(make()).model_construct(**{**make().model_dump(), "confirmed_by_owner": True,
                                          "rejected_by_owner": True})
    with pytest.raises(ValueError):
        s.add_rate(bad)
    assert _count(s, "rates") + _count(s, "freight_rates") + _count(s, "rate_ids") == 0
    assert s.new_id("x") == "x_1"  # the counter did not move either


def test_existing_valid_rate_models_still_store(open_store):
    s = open_store()
    s.seed()  # seed rows: confirmed, default rejected False, no ids
    minimal = Rate(party_id="s_new", material="HR sheet", rate_per_kg_ex_gst=D("61"), basis=Basis.ex_works,
                   quoted_on=date(2026, 12, 1), valid_until=date(2026, 12, 8))  # every optional field left out
    rid = s.add_rate(minimal)
    assert s.get_rate(rid) == minimal
    assert s.decide_rate(rid, confirm=False) == "rejected"


def test_postgres_schema_has_the_rate_checks():
    pg = postgresql.dialect()
    for name in ("rates", "freight_rates"):
        ddl = str(CreateTable(sq.metadata.tables[name]).compile(dialect=pg))
        assert "CHECK (NOT (confirmed_by_owner AND rejected_by_owner))" in ddl


def test_a_rejected_rate_stays_out_of_costing_after_reopening(open_store):
    from engine import cost_enquiry
    from shared.models import Enquiry as E
    s = open_store()
    s.seed()
    cheap = s.add_rate(_rate(party_id="s_new", rate_per_kg_ex_gst=D("50.00"), valid_until=date(2026, 12, 31)))
    assert s.decide_rate(cheap, confirm=True) == "confirmed"
    wrong = s.add_rate(_rate(party_id="s_gupta", rate_per_kg_ex_gst=D("10.00"), valid_until=date(2026, 12, 31)))
    assert s.decide_rate(wrong, confirm=False) == "rejected"
    s.close()
    s2 = open_store()
    rates = s2.rates_for("MS angle")
    assert wrong not in [r.id for r in rates] and cheap in [r.id for r in rates]
    e = E(id="enq_c", buyer_id="b_auto", product="steel bracket", qty=500, place="Pune", created_at=T0)
    res = cost_enquiry(e, rates, s2.freight_rates(), s2.recipe_for("steel bracket"), s2.settings(), date(2026, 12, 4))
    assert res.best_supplier_id == "s_new" and wrong not in res.stale_rate_ids
    assert all("10.00" not in line.label for line in res.breakdown)


# ================================================================ Phase B: approvals
def _approval(aid="appr_1", **kw):
    base = dict(id=aid, run_id="run_x", action="request_rates", args={"material": "MS angle"},
                preview_text="Namaste ji", to_party_id="s_sharma", created_at=T0)
    return ApprovalRequest(**{**base, **kw})


def test_decide_approval_writes_all_four_fields_together_and_survives_reopen(open_store):
    s = open_store()
    s.add_approval(_approval())
    won = s.decide_approval("appr_1", ApprovalStatus.approved, by="owner_whatsapp", note="ok")
    row = _rows(s, "approvals")[0]
    assert (row["status"], row["decided_by"], row["owner_note"]) == ("approved", "owner_whatsapp", "ok")
    assert row["decided_at"] == won.decided_at
    s.close()
    s2 = open_store()
    assert s2.get_approval("appr_1") == won
    assert s2.decide_approval("appr_1", ApprovalStatus.rejected, by="owner_dashboard") is None
    assert [a.id for a in s2.list_approvals("approved")] == ["appr_1"] and s2.list_approvals("pending") == []


@pytest.mark.parametrize("statuses", [("approved", "approved"), ("approved", "rejected")])
def test_concurrent_approval_decisions_from_independent_instances_have_one_winner(open_store, statuses):
    stores = [open_store() for _ in range(6)]
    for round_ in range(5):
        aid = f"appr_c{round_}"
        stores[0].add_approval(_approval(aid))
        barrier, won = threading.Barrier(len(stores)), []

        def go(i, st):
            barrier.wait()
            want = ApprovalStatus(statuses[i % 2])
            got = st.decide_approval(aid, want, by=f"s{i}")
            if got is not None:
                won.append((i, want, got))
        threads = [threading.Thread(target=go, args=(i, st)) for i, st in enumerate(stores)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert len(won) == 1
        i, want, got = won[0]
        assert got.status == want and got.decided_by == f"s{i}"
        assert stores[-1].get_approval(aid) == got


def test_concurrent_creation_from_independent_instances_has_one_winner(open_store):
    stores = [open_store() for _ in range(6)]
    barrier, won, refused = threading.Barrier(len(stores)), [], []

    def go(i, st):
        barrier.wait()
        try:
            st.add_approval(_approval("appr_same", preview_text=f"Namaste ji, version {i}"))
            won.append(i)
        except ValueError:
            refused.append(i)
    threads = [threading.Thread(target=go, args=(i, st)) for i, st in enumerate(stores)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(won) == 1 and len(refused) == 5
    assert stores[-1].get_approval("appr_same").preview_text == f"Namaste ji, version {won[0]}"
    assert _count(stores[0], "approvals") == 1


def test_a_duplicate_cannot_undo_a_decision_made_by_another_instance(open_store):
    a, b = open_store(), open_store()
    a.add_approval(_approval())
    decided = b.decide_approval("appr_1", ApprovalStatus.approved, by="owner_whatsapp")
    with pytest.raises(ValueError):
        a.add_approval(_approval())
    assert open_store().get_approval("appr_1") == decided


def test_a_failed_approval_decision_rolls_back(open_store, monkeypatch):
    s = open_store()
    s.add_approval(_approval())

    def boom(*a, **k):
        raise RuntimeError("read failed")
    monkeypatch.setattr(sq, "_approval_from_row", boom)
    with pytest.raises(RuntimeError):
        s.decide_approval("appr_1", ApprovalStatus.approved, by="owner_dashboard")
    monkeypatch.undo()
    got = s.get_approval("appr_1")
    assert got.status == ApprovalStatus.pending and got.decided_at is None and got.decided_by is None


# ================================================================ Phase B: reads and settings survive a restart
def test_runs_steps_outbox_parties_and_settings_survive_reopen(open_store):
    s = open_store(owner_phone="910000000099")
    s.seed()
    s.save_run(AgentRun(id="run_1", event_id="ev_1", status="done", started_at=T0))
    s.add_step(AgentStep(run_id="run_1", idx=0, type=StepType.final, summary="done", at=T0))
    s.outbox_owner("hello", "run_1")
    s.save_settings(Settings(floor_pct=D("0.17"), target_pct=D("0.22"), owner_phone="919999999999"))
    s.close()
    s2 = open_store(owner_phone="910000000099")
    assert [r.id for r in s2.list_runs()] == ["run_1"]
    assert [st.summary for st in s2.steps_for("run_1")] == ["done"]
    assert s2.owner_messages() == ["hello"] and _rows(s2, "owner_outbox")[0]["run_id"] == "run_1"
    assert len(s2.list_parties()) == 9
    got = s2.settings()
    assert str(got.floor_pct) == "0.17" and str(got.target_pct) == "0.22"
    assert got.owner_phone == "910000000099"  # configuration, not the number that was sent
    with s2.engine.connect() as c:
        assert "919999999999" not in str(c.execute(text("SELECT * FROM settings")).all())


def test_save_settings_before_any_seed_creates_the_row(open_store):
    s = open_store()
    s.save_settings(Settings(floor_pct=D("0.10")))
    assert s.settings().floor_pct == D("0.10") and _count(s, "settings") == 1
    s.seed()  # the seed keeps the owner's saved settings
    assert s.settings().floor_pct == D("0.10")
