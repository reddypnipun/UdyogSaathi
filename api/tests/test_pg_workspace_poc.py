"""Batch 5.2a: PostgreSQL workspace-isolation proof of concept (P1-P9, P10 part 2, P11, P13). OWNER: Tarang.

OPT-IN. Skipped unless TEST_POSTGRES_URL is set; then it must name the disposable PoC database (127.0.0.1 or
localhost, port 55432, database udyog_poc, user udyog_poc, psycopg) or every test FAILS before any connection is made.
DATABASE_URL and .env are never read. No Gemini, Groq, WhatsApp or other network call is made (FakeLLM, dry run, real
network blocked).

What runs: the real api.store_sql.SqlStore methods through api/tests/workspace_poc.py (see its POC-OVERRIDE list),
one PostgreSQL schema per workspace, one shared engine. Every schema and role is random, tracked and dropped by this
module; the database, the public schema and every other schema and role are left alone.

P13 (scalability) also needs POC_SCALE_WORKSPACES=<n> and prints its measurements (run with -s).
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from statistics import median

import httpx
import psycopg
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError, ProgrammingError

import api.deps
import api.store_sql as sq
from agent import business_identity as bi
from agent.llm import FakeLLM
from api import whatsapp
from api.tests import test_store_contract as contract
from api.tests import workspace_poc as poc
from shared.models import (AgentEvent, AgentRun, AgentStep, ApprovalRequest, ApprovalStatus, Basis, Channel,
                           DeliveryStatus, Enquiry, EventKind, GstMode, MemoryNote, QuoteDraft, RawInput, Rate,
                           Settings, StepType, Unit)

pytestmark = pytest.mark.skipif(not (os.environ.get(poc.ENV_VAR) or "").strip(),
                                reason="opt-in PostgreSQL experiment: TEST_POSTGRES_URL is not set (Batch 5.2a)")

SEED_SETTINGS = contract.SEED_DATA["settings"]
OWNER = "910000000099"  # fake demo number (same as the existing tests)
T0 = datetime(2026, 12, 7, 10, 0, 0)
STORE_TABLES = sorted(sq.metadata.tables)


# ================================================================ fixtures
class PG:
    def __init__(self, url, engine, tracker, cp):
        self.url, self.engine, self.tracker, self.cp = url, engine, tracker, cp


@pytest.fixture(scope="module")
def pg():
    url = poc.poc_database_url()  # validated before any connection; a wrong target raises UnsafeTarget here
    engine = poc.make_shared_engine(url, pool_size=5, max_overflow=10, pool_timeout=30)
    tracker = poc.Tracker(engine)
    try:
        with engine.connect() as c:  # defence in depth, after connecting: is this really the PoC database?
            who = c.execute(text("SELECT current_database(), current_user, current_setting('server_version_num')"
                                 "::int")).one()
            assert (who[0], who[1]) == (poc.ALLOWED_DATABASE, poc.ALLOWED_BOOTSTRAP_USER), "unexpected target"
            assert who[2] >= 160000, "the PoC expects PostgreSQL 16"
            in_public = [t for t in STORE_TABLES
                         if c.execute(text("SELECT to_regclass(:n)"), {"n": f"public.{t}"}).scalar() is not None]
            assert not in_public, ("the public schema already holds store tables; the PoC needs them absent to prove "
                                   "that nothing lands in or is read from public. Nothing was changed.")
        cp = tracker.create_control()
        yield PG(url, engine, tracker, cp)
    finally:
        failed = tracker.drop_all()
        engine.dispose()
        assert not failed, f"cleanup could not drop: {failed}"


@pytest.fixture
def make_ws(pg):
    """Provision a fresh, seeded workspace schema (one transaction) and return the real SqlStore for it. Dropped at the
    end of the test."""
    made = []

    def make(*, seed=True, owner_phone="", engine=None):
        name = pg.tracker.new_schema()
        made.append(name)
        poc.provision_workspace(pg.engine, name, cp=pg.cp, workspace_id=f"wsid_{name}", seed=seed)
        return poc.WorkspaceSqlStore(engine or pg.engine, name, owner_phone=owner_phone)
    yield make
    for name in made:
        pg.tracker.drop_schema(name)
    with pg.engine.begin() as c:
        c.execute(pg.cp.workspaces.delete().where(pg.cp.workspaces.c.schema_name.in_(made)))


def no_store_tables_in_public(engine):
    with engine.connect() as c:
        return all(c.execute(text("SELECT to_regclass(:n)"), {"n": f"public.{t}"}).scalar() is None
                   for t in STORE_TABLES)


def race(n, fn, timeout=60):
    """n threads start together; returns their results in order. Any thread exception fails the test."""
    barrier, out, errors = threading.Barrier(n), [None] * n, []

    def go(i):
        try:
            barrier.wait(10)
            out[i] = fn(i)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=go, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join(timeout) for t in ts]
    assert not errors, [type(e).__name__ for e in errors]
    return out


def approval(aid, preview="Namaste ji, PoC", **kw):
    return ApprovalRequest(**{"id": aid, "run_id": "run_poc", "action": "request_rates",
                              "args": {"material": "MS angle", "qty_hint": None}, "preview_text": preview,
                              "to_party_id": "s_sharma", "created_at": T0, **kw})


def awaiting_rate(rid=None, price="83.10"):
    return Rate(id=rid, party_id="s_sharma", material="MS angle", rate_per_kg_ex_gst=D(price), gst_pct=D("18"),
                basis=Basis.delivered, quoted_on=date(2026, 12, 3), valid_until=date(2026, 12, 10))


def settings_with(**kw):
    return Settings(**{**SEED_SETTINGS, **kw})


# ================================================================ P1: the existing store contract, per schema
# Every test of api/tests/test_store_contract.py that takes the `store` or `owned` fixture runs here unchanged against a
# schema-mapped SqlStore. A second, seeded "bystander" workspace on the same engine must be byte-for-byte unchanged
# afterwards (full row comparison of every table, not counts).
_NOT_STORE_TESTS = {"test_inmemory_decide_approval_checks_and_changes_under_one_lock"}  # InMemoryStore only
P1_CONTRACT_TESTS = sorted(n for n, f in vars(contract).items()
                           if n.startswith("test_") and callable(f) and n not in _NOT_STORE_TESTS)
for _name in P1_CONTRACT_TESTS:
    globals()["test_p1_contract__" + _name[len("test_"):]] = getattr(contract, _name)


def _with_bystander(pg, make_ws, owner_phone):
    store, bystander = make_ws(owner_phone=owner_phone), make_ws()
    before = poc.snapshot(pg.engine, bystander.schema)
    return store, bystander, before


@pytest.fixture
def store(pg, make_ws, monkeypatch):
    monkeypatch.delenv("OWNER_PHONE", raising=False)
    s, bystander, before = _with_bystander(pg, make_ws, "")
    yield s
    assert poc.snapshot(pg.engine, bystander.schema) == before, "the bystander workspace changed"


@pytest.fixture
def owned(pg, make_ws, monkeypatch):
    monkeypatch.setenv("OWNER_PHONE", OWNER)
    s, bystander, before = _with_bystander(pg, make_ws, OWNER)
    yield s
    assert poc.snapshot(pg.engine, bystander.schema) == before, "the bystander workspace changed"


def test_p1_the_contract_suite_was_imported():
    assert len(P1_CONTRACT_TESTS) >= 40
    assert all(f"test_p1_contract__{n[5:]}" in globals() for n in P1_CONTRACT_TESTS)


# P1: protocol methods the contract file does not exercise
def test_p1_list_enquiries_materials_and_price_history(store):
    for i, minute in enumerate((5, 9, 1)):
        store.add_enquiry(Enquiry(id=f"enq_p{i}", buyer_id="b_auto", product="steel bracket", qty=100 + i,
                                  place="Pune", freight_payer="buyer", created_at=T0.replace(minute=minute)))
    assert [e.id for e in store.list_enquiries()] == ["enq_p1", "enq_p0", "enq_p2"]
    store.add_rate(awaiting_rate(price="80").model_copy(update={"material": "HR sheet"}))
    assert store.materials() == ["HR sheet", "MS angle"]
    hist = store.price_history()
    assert hist == sorted(hist, key=lambda h: h["month"]) and len(hist) == len(contract.SEED_DATA["price_history"])
    assert all(isinstance(h["avg_rate_per_kg"], D) and h["source"] == "seed:steel_brackets.json" for h in hist)


def test_p1_record_delivery_state_machine(store):
    store.add_approval(approval("appr_m"))
    assert store.record_delivery("appr_m", DeliveryStatus.awaiting_manual_send) is False  # pending: no record
    store.decide_approval("appr_m", ApprovalStatus.approved, by="poc")
    assert store.record_delivery("appr_m", DeliveryStatus.awaiting_manual_send) is True
    assert store.record_delivery("appr_m", DeliveryStatus.awaiting_manual_send) is False
    assert store.record_delivery("appr_m", DeliveryStatus.owner_confirmed_sent) is True
    assert store.get_approval("appr_m").delivery_status == DeliveryStatus.owner_confirmed_sent
    store.add_approval(approval("appr_c"))
    store.decide_approval("appr_c", ApprovalStatus.approved, by="poc")
    assert store.record_delivery("appr_c", DeliveryStatus.sending) is True
    assert store.record_delivery("appr_c", DeliveryStatus.dry_run) is True
    assert store.record_delivery("appr_c", DeliveryStatus.accepted, message_id="x") is False
    store.add_approval(approval("appr_r"))
    store.decide_approval("appr_r", ApprovalStatus.rejected, by="poc")
    assert store.record_delivery("appr_r", DeliveryStatus.refused, error="G7") is True
    assert store.get_approval("appr_r").delivery_error == "G7"


def test_p1_save_settings_and_results_is_compare_and_set(store):
    seeded = store.settings()
    assert store.save_settings_and_results(seeded, settings_with(floor_pct="0.16"), []) is True
    assert store.save_settings_and_results(seeded, settings_with(floor_pct="0.17"), []) is False  # stale
    assert store.settings().floor_pct == D("0.16")


def test_p1_seed_again_changes_nothing(pg, store):
    before = poc.snapshot(pg.engine, store.schema)
    store.seed()  # the normal path: its own translated transaction
    assert poc.snapshot(pg.engine, store.schema) == before


# ================================================================ P2: independent data, identical ids
def test_p2_identical_ids_hold_independent_records(pg, make_ws):
    a, b = make_ws(), make_ws()
    assert [r.id for r in a.rates_for("MS angle")] == [r.id for r in b.rates_for("MS angle")] == \
        ["rate_1", "rate_2", "rate_3", "rate_4"]
    b_before = poc.snapshot(pg.engine, b.schema)

    # every kind of write in A, using ids that also exist (or will exist) in B
    a.add_rate(awaiting_rate("rate_same", "83.10"))
    assert a.decide_rate("rate_same", confirm=True) == "confirmed"
    assert a.decide_rate("rate_1", confirm=False) == "conflict"
    a.add_approval(approval("appr_same", preview="Namaste ji, A"))
    a.decide_approval("appr_same", ApprovalStatus.approved, by="owner_a")
    assert a.record_delivery("appr_same", DeliveryStatus.awaiting_manual_send) is True
    a.save_settings(settings_with(floor_pct="0.16"))
    a.save_raw_input(RawInput(id="raw_same", party_id="s_sharma", channel=Channel.text, text="A text",
                              received_at=T0))
    a.add_enquiry(Enquiry(id="enq_same", buyer_id="b_auto", product="steel bracket", qty=500, place="Pune",
                          freight_payer="buyer", created_at=T0))
    a.add_note(MemoryNote(id="note_same", party_id="s_sharma", text="A note", created_at=T0))
    a.save_run(AgentRun(id="run_same", event_id="ev_a", status="done", started_at=T0))
    a.add_step(AgentStep(run_id="run_same", idx=0, type=StepType.llm, summary="A step", payload={}, at=T0))
    a.outbox_owner("A owner note", "run_same")
    with a._write() as c:  # no protocol method writes recipes; a direct write proves the table is per schema too
        c.execute(update(sq.recipes).where(sq.recipes.c.product == "steel bracket").values(kg_per_piece=D("0.9")))
    a_ids = [a.new_id("run") for _ in range(5)]

    assert poc.snapshot(pg.engine, b.schema) == b_before  # B: every row of every table unchanged

    # now B writes the same ids with different content; A's records stay A's
    assert b.new_id("run") == a_ids[0]  # independent counters: identical generated ids are expected
    b.add_rate(awaiting_rate("rate_same", "91.40"))
    b.add_approval(approval("appr_same", preview="Namaste ji, B"))
    b.save_raw_input(RawInput(id="raw_same", party_id="s_gupta", channel=Channel.text, text="B text",
                              received_at=T0))
    b.save_run(AgentRun(id="run_same", event_id="ev_b", status="running", started_at=T0))
    assert a.get_rate("rate_same").rate_per_kg_ex_gst == D("83.10") and a.get_rate("rate_same").confirmed_by_owner
    assert b.get_rate("rate_same").rate_per_kg_ex_gst == D("91.40") and not b.get_rate("rate_same").confirmed_by_owner
    ga, gb = a.get_approval("appr_same"), b.get_approval("appr_same")
    assert (ga.status, ga.preview_text, ga.decided_by, ga.delivery_status) == \
        (ApprovalStatus.approved, "Namaste ji, A", "owner_a", DeliveryStatus.awaiting_manual_send)
    assert (gb.status, gb.preview_text, gb.decided_by, gb.delivery_status) == \
        (ApprovalStatus.pending, "Namaste ji, B", None, None)
    assert a.settings().floor_pct == D("0.16") and b.settings() == settings_with()
    assert (a.get_raw_input("raw_same").text, b.get_raw_input("raw_same").text) == ("A text", "B text")
    assert a.get_enquiry("enq_same") is not None and b.get_enquiry("enq_same") is None
    assert [n.text for n in a.notes_for("s_sharma")] == ["A note"] and b.notes_for("s_sharma") == []
    assert [r.event_id for r in a.list_runs()] == ["ev_a"] and [r.event_id for r in b.list_runs()] == ["ev_b"]
    assert [s.summary for s in a.steps_for("run_same")] == ["A step"] and b.steps_for("run_same") == []
    assert a.owner_messages() == ["A owner note"] and b.owner_messages() == []
    seeded_kg = D(contract.SEED_DATA["recipes"][0]["kg_per_piece"])
    assert (a.recipe_for("steel bracket").kg_per_piece, b.recipe_for("steel bracket").kg_per_piece) == \
        (D("0.9"), seeded_kg)
    assert b.decide_approval("appr_same", ApprovalStatus.rejected, by="owner_b").status == ApprovalStatus.rejected
    assert a.get_approval("appr_same").status == ApprovalStatus.approved


# ================================================================ P3: concurrency across workspaces, shared engine
def test_p3_approval_decisions_have_one_winner_per_workspace(make_ws):
    a, b = make_ws(), make_ws()
    for round_ in range(3):
        aid = f"appr_p3_{round_}"
        a.add_approval(approval(aid))
        b.add_approval(approval(aid))
        stores = [a, b] * 4

        def go(i):
            st = ApprovalStatus.approved if (i // 2) % 2 else ApprovalStatus.rejected
            return stores[i].decide_approval(aid, st, by=f"t{i}")
        out = race(8, go)
        for which, s in ((0, a), (1, b)):
            won = [(i, o) for i, o in enumerate(out) if i % 2 == which and o is not None]
            assert len(won) == 1, f"workspace {which}: {len(won)} winners"
            final = s.get_approval(aid)
            assert (final.status, final.decided_by) == (won[0][1].status, f"t{won[0][0]}")


def test_p3_delivery_claims_have_one_winner_per_workspace(make_ws):
    a, b = make_ws(), make_ws()
    for round_ in range(3):
        aid = f"appr_claim_{round_}"
        for s in (a, b):
            s.add_approval(approval(aid))
            s.decide_approval(aid, ApprovalStatus.approved, by="poc")
        stores = [a, b] * 4
        out = race(8, lambda i: stores[i].record_delivery(aid, DeliveryStatus.awaiting_manual_send))
        assert sum(out[0::2]) == 1 and sum(out[1::2]) == 1, out
        assert a.get_approval(aid).delivery_status == b.get_approval(aid).delivery_status == \
            DeliveryStatus.awaiting_manual_send


def test_p3_rate_decisions_have_one_winner_per_workspace(make_ws):
    a, b = make_ws(), make_ws()
    for round_ in range(3):
        rid = f"rate_p3_{round_}"
        a.add_rate(awaiting_rate(rid))
        b.add_rate(awaiting_rate(rid))
        stores = [a, b] * 4
        out = race(8, lambda i: stores[i].decide_rate(rid, confirm=(i // 2) % 2 == 0))
        for which, s in ((0, a), (1, b)):
            mine = out[which::2]
            winners = [o for o in mine if o in ("confirmed", "rejected")]
            assert len(winners) == 1, mine
            assert set(mine) - set(winners) <= {"already_confirmed", "already_rejected", "conflict"}
            r = s.get_rate(rid)
            assert (r.confirmed_by_owner, r.rejected_by_owner) == (winners[0] == "confirmed",
                                                                  winners[0] == "rejected")


def test_p3_settings_compare_and_set_and_ids_are_independent_per_workspace(make_ws):
    a, b = make_ws(), make_ws()
    expected = a.settings()
    assert expected == b.settings()
    candidates = {0: [f"0.15{k}" for k in range(1, 5)], 1: [f"0.14{k}" for k in range(1, 5)]}
    stores = [a, b] * 4
    out = race(8, lambda i: stores[i].save_settings_and_results(
        expected, settings_with(floor_pct=candidates[i % 2][i // 2]), []))
    assert sum(out[0::2]) == 1 and sum(out[1::2]) == 1, out
    assert str(a.settings().floor_pct) in candidates[0] and str(b.settings().floor_pct) in candidates[1]

    ids = race(16, lambda i: [stores[i % 2].new_id("x") for _ in range(10)])
    a_ids = [x for i, chunk in enumerate(ids) if i % 2 == 0 for x in chunk]
    b_ids = [x for i, chunk in enumerate(ids) if i % 2 == 1 for x in chunk]
    assert len(set(a_ids)) == len(a_ids) == 80 and len(set(b_ids)) == len(b_ids) == 80
    assert set(a_ids) & set(b_ids)  # identical ids in different workspaces are expected


# ================================================================ P4: one pooled connection shared by both schemas
@pytest.fixture
def one_conn_engine(pg):
    e = poc.make_shared_engine(pg.url, pool_size=1, max_overflow=0, pool_timeout=20)
    yield e
    e.dispose()


def backend_pid(store):
    with store._read() as c:
        assert poc.connection_workspace(c) == store.schema  # exact mapping; tolerates only SQLAlchemy's own alias
        return c.execute(select(func.pg_backend_pid())).scalar_one()


def test_p4_alternating_workspaces_reuse_one_connection_without_leaking(make_ws, one_conn_engine):
    a = make_ws(engine=one_conn_engine)
    b = make_ws(engine=one_conn_engine)
    with one_conn_engine.connect() as c:
        baseline_path = c.execute(text("SHOW search_path")).scalar_one()
    pids = set()
    for i in range(40):
        s = (a, b)[i % 2]
        s.outbox_owner(f"{s.schema}-{i}", "run_p4")
        pids.add(backend_pid(s))
        assert one_conn_engine.pool.checkedout() == 0
    assert len(pids) == 1  # the same physical connection served both workspaces
    assert a.owner_messages(100) == [f"{a.schema}-{i}" for i in range(0, 40, 2)]
    assert b.owner_messages(100) == [f"{b.schema}-{i}" for i in range(1, 40, 2)]
    with one_conn_engine.connect() as c:  # a plain connection afterwards carries no translation, same search_path
        assert "schema_translate_map" not in c.get_execution_options()
        assert c.execute(select(func.pg_backend_pid())).scalar_one() in pids
        assert c.execute(text("SHOW search_path")).scalar_one() == baseline_path
        with pytest.raises(ProgrammingError) as e:  # untranslated: does not reach either workspace
            c.execute(select(sq.meta))
        assert isinstance(e.value.orig, psycopg.errors.UndefinedTable)


class Boom(RuntimeError):
    pass


def test_p4_rollbacks_and_errors_leave_the_next_workspace_operation_clean(make_ws, one_conn_engine):
    a = make_ws(engine=one_conn_engine)
    b = make_ws(engine=one_conn_engine)
    pid = backend_pid(a)
    with pytest.raises(Boom):  # application exception mid-transaction in A
        with a._write() as c:
            c.execute(sq.owner_outbox.insert().values(text="rolled back", run_id=None, created_at=datetime.now()))
            raise Boom()
    b.outbox_owner("b after a's rollback", "run_p4")
    assert a.owner_messages() == [] and b.owner_messages() == ["b after a's rollback"]
    with pytest.raises(DBAPIError):  # database error mid-transaction in A
        with a._read() as c:
            c.execute(text("SELECT 1/0"))
    assert b.get_party("s_sharma").name == "Sharma Steel" and backend_pid(b) == pid
    a.add_approval(approval("appr_p4"))
    with pytest.raises(ValueError):  # integrity error in A (duplicate id): rolled back
        a.add_approval(approval("appr_p4", preview="changed"))
    assert b.add_approval(approval("appr_p4", preview="B's own")) == "appr_p4"  # same id, other schema: fine
    assert (a.get_approval("appr_p4").preview_text, b.get_approval("appr_p4").preview_text) == \
        ("Namaste ji, PoC", "B's own")
    assert backend_pid(a) == backend_pid(b) == pid and one_conn_engine.pool.checkedout() == 0


def test_p4_contention_on_one_connection_serialises_without_crossing(make_ws, one_conn_engine):
    a = make_ws(engine=one_conn_engine)
    b = make_ws(engine=one_conn_engine)
    stores = [a, b] * 3

    def go(i):
        for k in range(10):
            stores[i].outbox_owner(f"{stores[i].schema}:{i}:{k}", "run_p4")
        return True
    race(6, go)
    for s in (a, b):
        msgs = s.owner_messages(100)
        assert len(msgs) == 30 and all(m.startswith(s.schema + ":") for m in msgs)


# ================================================================ P5: restricted runtime role, empty search_path
def test_p5_a_restricted_role_with_an_empty_search_path_fails_closed(pg, make_ws):
    a, b = make_ws(), make_ws()
    role, password = pg.tracker.create_runtime_role([a.schema, b.schema])
    role_engine = poc.make_shared_engine(pg.url.set(username=role, password=password), runtime_role=role,
                                         pool_size=2, max_overflow=0, pool_timeout=20)
    try:
        with role_engine.connect() as c:
            who = c.execute(text("SELECT current_user, current_schema(), current_schemas(false), "
                                 "(SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user)")).one()
            assert who[0] == role and who[1] is None and list(who[2]) == [] and who[3] is False

        untranslated = [select(sq.parties), select(sq.meta), select(sq.approvals),
                        sq.owner_outbox.insert().values(text="x", run_id=None, created_at=datetime.now()),
                        update(sq.approvals).values(status="approved")]
        for stmt in untranslated:
            with role_engine.connect() as c:
                with pytest.raises(ProgrammingError) as e:
                    c.execute(stmt)
                assert isinstance(e.value.orig, psycopg.errors.UndefinedTable), type(e.value.orig).__name__

        ra = poc.WorkspaceSqlStore(role_engine, a.schema)  # translated: works on a granted schema
        ra.outbox_owner("written by the runtime role", "run_p5")
        assert ra.get_party("s_sharma").name == "Sharma Steel" and ra.new_id("run")
        assert a.owner_messages()[-1] == "written by the runtime role"
        assert "written by the runtime role" not in b.owner_messages()

        # Not tenant authorization: the same shared role reaches every schema it was granted.
        rb = poc.WorkspaceSqlStore(role_engine, b.schema)
        assert rb.get_party("s_sharma") is not None
        # Only revoking the grant makes the database itself refuse B.
        pg.tracker.revoke_schema(role, b.schema)
        with pytest.raises(ProgrammingError) as e:
            rb.get_party("s_sharma")
        assert isinstance(e.value.orig, psycopg.errors.InsufficientPrivilege)

        with role_engine.connect() as c:  # and it cannot create objects in public
            with pytest.raises(ProgrammingError) as e:
                c.execute(text("CREATE TABLE public.poc_probe (x int)"))
            assert isinstance(e.value.orig, psycopg.errors.InsufficientPrivilege)
    finally:
        role_engine.dispose()
        pg.tracker.drop_role(role)


# ================================================================ P6: explicit schema inspection
def test_p6_explicit_inspection_flags_only_the_broken_workspace(pg, make_ws):
    good, broken = make_ws(), make_ws()
    with pg.engine.begin() as c:
        c.execute(text(f"ALTER TABLE {poc.quote_ident(broken.schema)}.parties DROP COLUMN city"))
        c.execute(text(f"ALTER TABLE {poc.quote_ident(broken.schema)}.rates DROP CONSTRAINT ck_rates_one_decision"))
    poc.check_schema_in(pg.engine, good.schema)
    with pytest.raises(sq.SchemaMismatchError) as e:
        poc.check_schema_in(pg.engine, broken.schema)
    msg = str(e.value)
    assert "parties lacks columns city" in msg and "ck_rates_one_decision" in msg
    assert broken.schema in msg and good.schema not in msg
    with pg.engine.connect() as c:  # on a connection mapped to the good schema, the broken one is still found
        c.execution_options(schema_translate_map=poc.translate_map(good.schema))
        poc.check_schema_in(c, good.schema)
        with pytest.raises(sq.SchemaMismatchError):
            poc.check_schema_in(c, broken.schema)


def test_p6_an_empty_schema_passes_and_a_bad_name_is_refused_before_inspection(pg):
    name = pg.tracker.new_schema()
    with pg.engine.begin() as c:
        c.execute(text(f"CREATE SCHEMA {poc.quote_ident(name)}"))
    try:
        poc.check_schema_in(pg.engine, name)  # tables that do not exist yet are fine, as in production
    finally:
        pg.tracker.drop_schema(name)
    with pytest.raises(poc.InvalidSchemaName):
        poc.check_schema_in(pg.engine, "public")


def test_p6_finding_production_check_schema_does_not_see_a_mapped_workspace(pg, make_ws):
    """Observation: api.store_sql.check_schema ignores schema_translate_map (the Inspector reads the default schema),
    so on a connection mapped to a BROKEN workspace it reports nothing. Production needs check_schema(bind, schema)."""
    broken = make_ws()
    with pg.engine.begin() as c:
        c.execute(text(f"ALTER TABLE {poc.quote_ident(broken.schema)}.parties DROP COLUMN city"))
    with pg.engine.connect() as c:
        c.execution_options(schema_translate_map=poc.translate_map(broken.schema))
        sq.check_schema(c)  # no error: it looked at public, which has no store tables
    with pytest.raises(sq.SchemaMismatchError):
        poc.check_schema_in(pg.engine, broken.schema)


# ================================================================ P7: transactional provisioning
def test_p7_successful_provisioning_is_complete(pg):
    name = pg.tracker.new_schema()
    wid = f"wsid_{name}"
    try:
        poc.provision_workspace(pg.engine, name, cp=pg.cp, workspace_id=wid)
        assert poc.schema_exists(pg.engine, name)
        poc.check_schema_in(pg.engine, name)
        from sqlalchemy import inspect
        assert set(inspect(pg.engine).get_table_names(schema=name)) == set(STORE_TABLES)
        s = poc.WorkspaceSqlStore(pg.engine, name)
        assert len(s.list_parties()) == 9 and s.new_id("run") == "run_7"
        with pg.engine.connect() as c:
            assert c.execute(select(pg.cp.workspaces.c.state).where(pg.cp.workspaces.c.id == wid)).scalar() == \
                "active"
        assert no_store_tables_in_public(pg.engine)
    finally:
        pg.tracker.drop_schema(name)


@pytest.mark.parametrize("fail_at", [*poc.PROVISION_FAIL_POINTS, "mid_seed"])
def test_p7_a_failure_anywhere_leaves_no_schema_no_tables_and_no_control_row(pg, monkeypatch, fail_at):
    name = pg.tracker.new_schema()
    wid = f"wsid_{name}"
    if fail_at == "mid_seed":  # after parties, recipes, settings and material rates were inserted
        def boom(self, c, items):
            raise poc.InjectedFailure("mid_seed")
        monkeypatch.setattr(sq.SqlStore, "_seed_freight", boom)
    with pytest.raises(poc.InjectedFailure):
        poc.provision_workspace(pg.engine, name, cp=pg.cp, workspace_id=wid,
                                fail_at=None if fail_at == "mid_seed" else fail_at)
    assert not poc.schema_exists(pg.engine, name)
    with pg.engine.connect() as c:
        assert c.execute(select(pg.cp.workspaces).where(pg.cp.workspaces.c.id == wid)).first() is None
        assert c.execute(text("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                              "WHERE n.nspname = :n"), {"n": name}).scalar() == 0
    assert no_store_tables_in_public(pg.engine)
    pg.tracker.drop_schema(name)  # IF EXISTS: nothing to drop; keeps the tracker tidy


# ================================================================ P8: seeding and concurrent provisioning
def test_p8_seed_markers_and_counters_are_independent_and_reseeding_is_a_no_op(pg, make_ws):
    a, b = make_ws(), make_ws()
    for s in (a, b):
        with s._read() as c:
            keys = sorted(c.execute(select(sq.meta.c.key)).scalars())
        assert keys == ["seed:steel_brackets.json", "seed_price_history:steel_brackets.json"]
    assert [a.new_id("run") for _ in range(3)] == ["run_7", "run_8", "run_9"]
    assert b.new_id("run") == "run_7"  # B's counter did not move
    a.decide_rate(a.add_rate(awaiting_rate()), confirm=False)
    before = poc.snapshot(pg.engine, a.schema)
    a.seed()
    a.seed()
    assert poc.snapshot(pg.engine, a.schema) == before  # decisions kept, nothing duplicated


def test_p8_concurrent_seeding_of_one_unseeded_workspace_seeds_once(pg, make_ws):
    s = make_ws(seed=False)
    assert s.list_parties() == []
    race(6, lambda i: s.seed())
    assert [p.id for p in s.list_parties()] == [p["id"] for p in contract.SEED_DATA["parties"]]
    assert [r.id for r in s.rates_for("MS angle")] == ["rate_1", "rate_2", "rate_3", "rate_4"]
    with s._read() as c:
        assert c.execute(select(func.count()).select_from(sq.meta)).scalar() == 2
        assert c.execute(select(func.count()).select_from(sq.price_history)).scalar() == \
            len(contract.SEED_DATA["price_history"])


def test_p8_concurrent_provisioning_of_one_name_has_one_winner_and_leaves_one_complete_workspace(pg):
    """Repeat-safe seeding is not concurrent-safe provisioning: two provisioners of the SAME schema cannot both
    succeed. The loser must fail cleanly (its control row and DDL roll back) and the winner's workspace be complete."""
    name = pg.tracker.new_schema()
    try:
        def go(i):
            try:
                poc.provision_workspace(pg.engine, name, cp=pg.cp, workspace_id=f"wsid_{name}_{i}")
                return "ok"
            except DBAPIError as e:
                return type(e.orig).__name__
        out = race(2, go)
        assert out.count("ok") == 1, out
        assert len(poc.WorkspaceSqlStore(pg.engine, name).list_parties()) == 9
        with pg.engine.connect() as c:
            rows = c.execute(select(pg.cp.workspaces).where(pg.cp.workspaces.c.schema_name == name)).all()
        assert len(rows) == 1 and rows[0].state == "active"
    finally:
        pg.tracker.drop_schema(name)


def test_p8_concurrent_provisioning_of_different_workspaces_all_succeed(pg):
    names = [pg.tracker.new_schema() for _ in range(4)]
    try:
        race(4, lambda i: poc.provision_workspace(pg.engine, names[i], cp=pg.cp, workspace_id=f"wsid_{names[i]}"))
        for n in names:
            s = poc.WorkspaceSqlStore(pg.engine, n)
            assert len(s.list_parties()) == 9 and s.new_id("run") == "run_7"
    finally:
        for n in names:
            pg.tracker.drop_schema(n)


# ================================================================ P9: control-plane separation
def test_p9_control_statements_keep_their_schema_on_a_workspace_mapped_connection(pg, make_ws):
    a = make_ws()
    cw = pg.cp.workspaces
    with a._write() as c:  # a connection mapped to workspace A
        c.execute(cw.insert().values(id="wsid_p9", schema_name=poc.new_workspace_schema(), state="active"))
        assert c.execute(select(cw.c.id).where(cw.c.id == "wsid_p9")).scalar() == "wsid_p9"
        compiled = str(select(cw).compile(dialect=c.dialect))
        assert pg.cp.schema in compiled
    with pg.engine.connect() as c:  # untranslated, explicitly qualified: the row is in the control schema
        assert c.execute(text(f"SELECT state FROM {poc.quote_ident(pg.cp.schema)}.workspaces WHERE id = 'wsid_p9'"))\
            .scalar() == "active"
        assert c.execute(text("SELECT to_regclass(:n)"), {"n": f"{a.schema}.workspaces"}).scalar() is None
        c.execute(cw.delete().where(cw.c.id == "wsid_p9"))
        c.commit()


def test_p9_workspaces_are_selected_only_through_validated_control_rows(pg, make_ws):
    a = make_ws()
    cw = pg.cp.workspaces
    resolve = poc.control_plane_resolver(pg.engine, pg.cp)
    assert resolve(f"wsid_{a.schema}").schema == a.schema
    with pytest.raises(poc.UnknownWorkspace):
        resolve("wsid_unknown")
    tampered = {"wsid_t1": "public", "wsid_t2": "WS_0123456789ABCDEF",
                "wsid_t3": 'ws_0123456789abcdef"; DROP SCHEMA public CASCADE; --', "wsid_t4": pg.cp.schema}
    try:
        with pg.engine.begin() as c:
            for wid, schema in tampered.items():
                c.execute(cw.insert().values(id=wid, schema_name=schema, state="active"))
            c.execute(cw.insert().values(id="wsid_t5", schema_name=poc.new_workspace_schema(), state="provisioning"))
        for wid in tampered:
            with pytest.raises(poc.InvalidSchemaName):
                resolve(wid)
        with pytest.raises(poc.UnknownWorkspace):  # not active yet
            resolve("wsid_t5")
        for bad in ("public", a.schema.upper(), pg.cp.schema):
            with pytest.raises(poc.InvalidSchemaName):
                poc.WorkspaceSqlStore(pg.engine, bad)
    finally:
        with pg.engine.begin() as c:
            c.execute(cw.delete().where(cw.c.id.in_([*tampered, "wsid_t5"])))


# ================================================================ P10 (part 2): context -> real workspace stores
def test_p10_request_context_selects_the_real_workspace_store_under_concurrency(pg, make_ws):
    a, b = make_ws(), make_ws()
    reg = poc.WorkspaceRegistry(poc.control_plane_resolver(pg.engine, pg.cp))
    app = FastAPI()

    @app.post("/poc/outbox/{n}")
    def write(n: int):  # sync route: thread pool, like every UdyogSaathi route
        s = poc.require_store()
        time.sleep(random.random() / 100)
        s.outbox_owner(f"req-{n}", "run_p10")
        return {"schema": s.schema}

    app.add_middleware(poc.WorkspaceMiddleware, reg=reg)
    ids = {0: f"wsid_{a.schema}", 1: f"wsid_{b.schema}"}

    async def main():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://poc.test") as c:
            rs = await asyncio.gather(*(c.post(f"/poc/outbox/{n}", headers={"x-poc-workspace": ids[n % 2]})
                                        for n in range(24)))
            return [r.json()["schema"] for r in rs]
    got = asyncio.run(main())
    assert got == [(a.schema, b.schema)[n % 2] for n in range(24)]
    assert sorted(a.owner_messages(100)) == sorted(f"req-{n}" for n in range(0, 24, 2))
    assert sorted(b.owner_messages(100)) == sorted(f"req-{n}" for n in range(1, 24, 2))

    async def no_header():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://poc.test") as c:
            await c.post("/poc/outbox/99")
    with pytest.raises(poc.WorkspaceContextMissing):
        asyncio.run(no_header())
    assert "req-99" not in a.owner_messages(100) + b.owner_messages(100)


# ================================================================ P11: concurrent agent runs, two workspaces
class LazyLLM(FakeLLM):
    """FakeLLM whose tool inputs may be callables, filled in when the turn is played (as in test_store_flows)."""

    def chat(self, system, messages, tools):
        if self.script and isinstance(self.script[0], dict) and "input" in self.script[0]:
            self.script[0]["input"] = {k: (v() if callable(v) else v) for k, v in self.script[0]["input"].items()}
        return super().chat(system, messages, tools)


def test_p11_concurrent_agent_runs_stay_in_their_own_workspace(pg, make_ws, monkeypatch):
    for k, v in {"WHATSAPP_DRY_RUN": "1", "USE_FAKE_LLM": "1", "STT_PROVIDER": "fake"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("OWNER_PHONE", raising=False)

    def no_network(self, request):
        raise AssertionError(f"real network call attempted to {request.url.host}")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)

    a, b = make_ws(), make_ws()
    # identical note ids, different private business context
    a.add_note(MemoryNote(id="note_ctx", party_id="s_sharma", text="ALPHA-PRIVATE prefers morning calls",
                          created_at=T0))
    b.add_note(MemoryNote(id="note_ctx", party_id="s_sharma", text="BRAVO-PRIVATE prefers evening calls",
                          created_at=T0))
    wa, wb = f"wsid_{a.schema}", f"wsid_{b.schema}"
    reg = poc.WorkspaceRegistry(poc.control_plane_resolver(pg.engine, pg.cp))

    quote_text = "MS angle 83.50 delivered, GST 18% extra"
    draft = QuoteDraft(party_kind="supplier", material="MS angle", rate=D("83.50"), unit=Unit.kg,
                       gst_mode=GstMode.excluded, gst_pct=D("18"), basis=Basis.delivered,
                       valid_until=date.today() + timedelta(days=5), is_written=True)
    extracted = lambda: next(st.payload["data"] for st in b.steps_for(b.list_runs()[0].id)  # noqa: E731
                             if st.type == StepType.tool_result and st.name == "extract_quote")
    llms = {
        wa: [LazyLLM([{"tool": "notify_owner", "input": {"text": "ALPHA: Sharma Steel will send the rate."}}]),
             LazyLLM([{"tool": "request_rates", "input": {"party_ids": ["s_sharma"], "material": "MS angle"}}])],
        wb: [LazyLLM([{"tool": "extract_quote", "input": {"text": quote_text, "party_kind": "supplier"}},
                      {"tool": "stage_rate", "input": {"draft": extracted}},
                      {"text": "Staged."}], extractions={"QuoteDraft": [draft]})],
    }
    used = {wa: list(llms[wa]), wb: list(llms[wb])}
    llm_lock = threading.Lock()

    def llm_for_current_workspace():
        with llm_lock:
            return llms[poc.current_workspace_id()].pop(0)
    # The agent and api.deps.process_event are unchanged; only the store and LLM lookups follow the context.
    monkeypatch.setattr(api.deps, "get_store", poc.require_store)
    monkeypatch.setattr(api.deps, "get_llm", llm_for_current_workspace)

    # Each workspace run gets its own trusted business identity (Batch 5.3c.2 contract: a workspace store never falls
    # back to UNIT_NAME), bound in the worker thread next to its workspace context. Fictional names.
    unit_a, unit_b = "Kestrel Fabrication Works", "Marigold Steel Udyog"
    unbound_after = {}

    def workspace_a():
        with poc.use_workspace(reg, wa), bi.bind_business_identity(bi.BusinessIdentity(a.schema, unit_a)):
            s = poc.require_store()
            r1 = whatsapp.run_inbound(s, party_id="s_sharma", owner=False, text="ALPHA message: rate kal bhejunga",
                                      media_id=None, channel=Channel.text)
            r2 = api.deps.process_event(AgentEvent(id=s.new_id("ev"), kind=EventKind.owner_message,
                                                   text="Get Sharma's rate", created_at=datetime.now()))
            result = r1["status"], r2.status
        unbound_after[wa] = bi.current_identity() is None
        return result

    def workspace_b():
        with poc.use_workspace(reg, wb), bi.bind_business_identity(bi.BusinessIdentity(b.schema, unit_b)):
            r = whatsapp.run_inbound(poc.require_store(), party_id="s_sharma", owner=False, text=quote_text,
                                     media_id=None, channel=Channel.text)
            result = (r["status"],)
        unbound_after[wb] = bi.current_identity() is None
        return result

    out = race(2, lambda i: (workspace_a, workspace_b)[i]())
    assert out == [("done", "waiting_approval"), ("done",)], out
    # both bindings were released in their own worker threads; none ever reached this thread
    assert unbound_after == {wa: True, wb: True} and bi.current_identity() is None

    # rates staged only in B
    staged_b = [r for r in b.rates_for("MS angle", include_unconfirmed=True) if not r.confirmed_by_owner]
    assert [(r.rate_per_kg_ex_gst, r.party_id) for r in staged_b] == [(D("83.50"), "s_sharma")]
    assert all(r.confirmed_by_owner for r in a.rates_for("MS angle", include_unconfirmed=True))
    # approvals only in A
    (pa,) = a.list_approvals("pending")
    assert pa.action == "request_rates" and pa.to_party_id == "s_sharma"
    # the request names A's own business, never B's (and never the process-wide UNIT_NAME)
    assert unit_a in pa.preview_text and unit_b not in pa.preview_text
    env_unit = (os.environ.get("UNIT_NAME") or "").strip()  # api/tests/conftest.py sets it
    assert env_unit and env_unit not in pa.preview_text
    assert b.list_approvals() == []
    # runs, steps and owner notes stay where they ran
    assert len(a.list_runs()) == 2 and len(b.list_runs()) == 1
    a_steps = {st.name for r in a.list_runs() for st in a.steps_for(r.id)}
    b_steps = {st.name for r in b.list_runs() for st in b.steps_for(r.id)}
    assert {"notify_owner", "request_rates"} <= a_steps and not {"extract_quote", "stage_rate"} & a_steps
    assert {"extract_quote", "stage_rate"} <= b_steps and not {"notify_owner", "request_rates"} & b_steps
    assert "ALPHA: Sharma Steel will send the rate." in a.owner_messages()
    assert not any("ALPHA" in m for m in b.owner_messages())
    assert [r.text for r in a.recent_messages("s_sharma")] == ["ALPHA message: rate kal bhejunga"]
    assert [r.text for r in b.recent_messages("s_sharma")] == [quote_text]
    # each model saw only its own workspace's business context
    seen_a = json.dumps([c["messages"] for llm in used[wa] for c in llm.calls], default=str)
    seen_b = json.dumps([c["messages"] for llm in used[wb] for c in llm.calls], default=str)
    assert "ALPHA-PRIVATE" in seen_a and "BRAVO" not in seen_a and quote_text not in seen_a
    assert "BRAVO-PRIVATE" in seen_b and "ALPHA" not in seen_b
    assert all(not llms[w] for w in llms)  # every scripted run was used, in its own workspace


# ================================================================ P13: provisioning scalability (optional)
def _scale_count():
    raw = os.environ.get("POC_SCALE_WORKSPACES", "").strip()
    return int(raw) if raw.isdigit() else 0


@pytest.mark.skipif(_scale_count() == 0, reason="optional: set POC_SCALE_WORKSPACES=<n> (1-500) to measure")
def test_p13_provisioning_scalability(pg):
    n = _scale_count()
    assert 1 <= n <= 500, "POC_SCALE_WORKSPACES must be between 1 and 500"

    def db_stats():
        with pg.engine.connect() as c:
            return c.execute(text("SELECT pg_database_size(current_database()), (SELECT count(*) FROM pg_class), "
                                  "pg_total_relation_size('pg_catalog.pg_class'), "
                                  "pg_total_relation_size('pg_catalog.pg_attribute')")).one()
    before = db_stats()
    names, times = [], []
    try:
        for i in range(n):
            name = pg.tracker.new_schema()
            names.append(name)
            t0 = time.perf_counter()
            poc.provision_workspace(pg.engine, name, cp=pg.cp, workspace_id=f"wsid_{name}")
            times.append(time.perf_counter() - t0)
        after = db_stats()
        probes = {}
        for label, name in (("first", names[0]), ("middle", names[len(names) // 2]), ("last", names[-1])):
            t0 = time.perf_counter()
            poc.WorkspaceSqlStore(pg.engine, name).list_parties()
            probes[label] = time.perf_counter() - t0
        t0 = time.perf_counter()
        poc.check_schema_in(pg.engine, names[-1])
        inspect_s = time.perf_counter() - t0
    finally:
        t0 = time.perf_counter()
        for name in names:
            pg.tracker.drop_schema(name)
        drop_s = time.perf_counter() - t0
    mb = 1024 * 1024
    print("\nP13 provisioning scalability (disposable PoC database)")
    print(f"  workspaces provisioned        : {n}")
    print(f"  provision seconds min/med/max : {min(times):.3f} / {median(times):.3f} / {max(times):.3f}")
    print(f"  provision seconds total       : {sum(times):.2f}")
    print(f"  database size MB before/after : {before[0] / mb:.1f} / {after[0] / mb:.1f} "
          f"(+{(after[0] - before[0]) / mb / n:.3f} per workspace)")
    print(f"  pg_class rows before/after    : {before[1]} / {after[1]} (+{(after[1] - before[1]) / n:.1f} per "
          f"workspace)")
    print(f"  pg_class MB before/after      : {before[2] / mb:.2f} / {after[2] / mb:.2f}")
    print(f"  pg_attribute MB before/after  : {before[3] / mb:.2f} / {after[3] / mb:.2f}")
    print("  first read seconds (fresh store): " + ", ".join(f"{k} {v:.4f}" for k, v in probes.items()))
    print(f"  check_schema_in seconds (last): {inspect_s:.3f}")
    print(f"  drop seconds total            : {drop_s:.2f}")
