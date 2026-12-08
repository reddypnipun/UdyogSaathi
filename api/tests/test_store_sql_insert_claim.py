"""PostgreSQL-only defect found live (pg_verify, Supabase): record_delivery's first record never won. OWNER: Tarang.

Cause: SQLAlchemy closes the cursor of an INSERT without RETURNING before reading its rowcount, and psycopg 3
resets rowcount to -1 on close (sqlite3 keeps it). So `INSERT ... ON CONFLICT DO NOTHING` + `.rowcount == 1` was
always False on PostgreSQL although the row was inserted: every send claim lost (all decide() calls 409, nothing
sent, runs left waiting), and `refused` could never be recorded.

These tests run SqlStore on SQLite through a DB-API cursor that behaves like psycopg's (rowcount -1 once closed), so
the PostgreSQL behaviour is reproduced offline. Nothing leaves the machine.
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime

import pytest
from fastapi import HTTPException

import api.deps
import api.store_sql as store_sql
from api import approvals, whatsapp
from api.store_sql import SqlStore
from agent.templates import render
from shared.models import AgentRun, ApprovalRequest, ApprovalStatus, DeliveryStatus

OWNER = "910000000099"
UNIT = "Shree Ganesh Fabricators"


class PsycopgLikeCursor:
    """sqlite3 cursor whose rowcount is -1 after close(), as psycopg 3 does (BaseCursor._close -> _reset)."""

    def __init__(self, inner):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_closed", False)

    @property
    def rowcount(self):
        return -1 if self._closed else self._inner.rowcount

    def close(self):
        object.__setattr__(self, "_closed", True)
        self._inner.close()

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def __iter__(self):
        return iter(self._inner)


class PsycopgLikeConnection:
    def __init__(self, inner):
        object.__setattr__(self, "_inner", inner)

    def cursor(self, *a, **k):
        return PsycopgLikeCursor(self._inner.cursor(*a, **k))

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def __setattr__(self, name, value):  # e.g. isolation_level = None from the store's connect hook
        setattr(self._inner, name, value)


@pytest.fixture
def pg_like(monkeypatch, tmp_path):
    """SqlStore factory whose DB-API cursors lose rowcount on close, like psycopg."""
    path = tmp_path / "pg_like.db"
    real_create_engine = store_sql.create_engine

    def create_engine(url, **kw):
        connect_args = kw.pop("connect_args", {})
        return real_create_engine(url, creator=lambda: PsycopgLikeConnection(sqlite3.connect(str(path),
                                                                                             **connect_args)), **kw)
    monkeypatch.setattr(store_sql, "create_engine", create_engine)
    opened = []

    def make():
        s = SqlStore(f"sqlite:///{path.as_posix()}", owner_phone=OWNER)
        opened.append(s)
        return s
    yield make
    for s in opened:
        s.close()


def approval(aid, run_id="run_claim", preview="pg claim test", **kw):
    return ApprovalRequest(**{"id": aid, "run_id": run_id, "action": "request_rates",
                              "args": {"material": "MS angle", "qty_hint": None}, "preview_text": preview,
                              "to_party_id": "s_sharma", "created_at": datetime(2026, 12, 8, 10), **kw})


def test_the_harness_reproduces_psycopg_rowcount(pg_like):
    """Guard for the harness itself: a plain INSERT's rowcount reads -1, as on psycopg; UPDATE stays reliable."""
    s = pg_like()
    with s._write() as c:
        ins = c.execute(store_sql.meta.insert().values(key="probe", value="1"))
        upd = c.execute(store_sql.update(store_sql.meta).where(store_sql.meta.c.key == "probe").values(value="2"))
        assert ins.rowcount == -1 and upd.rowcount == 1


def test_first_send_claim_wins_and_a_second_loses(pg_like):
    s = pg_like()
    s.add_approval(approval("appr_c1"))
    s.decide_approval("appr_c1", ApprovalStatus.approved, by="test")
    assert s.record_delivery("appr_c1", DeliveryStatus.sending) is True
    assert s.record_delivery("appr_c1", DeliveryStatus.sending) is False
    assert s.record_delivery("appr_c1", DeliveryStatus.dry_run) is True
    assert s.record_delivery("appr_c1", DeliveryStatus.accepted, message_id="x") is False  # one-way: unchanged
    assert s.get_approval("appr_c1").delivery_status == DeliveryStatus.dry_run


def test_concurrent_claims_have_exactly_one_winner(pg_like):
    s = pg_like()
    s.add_approval(approval("appr_c2"))
    s.decide_approval("appr_c2", ApprovalStatus.approved, by="test")
    peers = [pg_like() for _ in range(4)]
    barrier, wins = threading.Barrier(4), [None] * 4

    def claim(i):
        barrier.wait(10)
        wins[i] = peers[i].record_delivery("appr_c2", DeliveryStatus.sending)
    ts = [threading.Thread(target=claim, args=(i,)) for i in range(4)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert sorted(wins) == [False, False, False, True]


@pytest.mark.parametrize("status", [DeliveryStatus.not_attempted, DeliveryStatus.sending])
def test_first_record_on_an_approved_approval_is_reported(pg_like, status):
    s = pg_like()
    s.add_approval(approval("appr_c3"))
    s.decide_approval("appr_c3", ApprovalStatus.approved, by="test")
    assert s.record_delivery("appr_c3", status) is True
    assert s.get_approval("appr_c3").delivery_status == status


def test_refused_is_recorded_exactly_once_on_a_rejected_approval(pg_like):
    s = pg_like()
    s.add_approval(approval("appr_c4"))
    s.decide_approval("appr_c4", ApprovalStatus.rejected, by="test")
    assert s.record_delivery("appr_c4", DeliveryStatus.sending) is False  # rules unchanged
    assert s.record_delivery("appr_c4", DeliveryStatus.refused, error="G7") is True
    assert s.record_delivery("appr_c4", DeliveryStatus.refused, error="G7") is False
    got = s.get_approval("appr_c4")
    assert (got.delivery_status, got.delivery_error) == (DeliveryStatus.refused, "G7")


def test_pending_or_missing_approvals_get_no_record(pg_like):
    s = pg_like()
    s.add_approval(approval("appr_c5"))
    assert s.record_delivery("appr_c5", DeliveryStatus.sending) is False
    assert s.record_delivery("appr_none", DeliveryStatus.sending) is False
    assert s.get_approval("appr_c5").delivery_status is None


def test_concurrent_decide_sends_once_and_settles_the_run(pg_like, monkeypatch):
    """End to end on the psycopg-like store: four approve requests (own store each), one simulated send."""
    for k, v in {"WHATSAPP_DRY_RUN": "1", "UNIT_NAME": UNIT, "OWNER_PHONE": OWNER, "USE_FAKE_LLM": "1"}.items():
        monkeypatch.setenv(k, v)
    whatsapp._clear_transport_log()
    events = []
    monkeypatch.setattr(api.deps, "process_event", events.append)
    s = pg_like()
    s.seed()
    preview = render("request_rates_no_qty", party_name=s.get_party("s_sharma").name, material="MS angle",
                     unit_name=UNIT)
    s.save_run(AgentRun(id="run_dec", event_id="ev_dec", status="waiting_approval", started_at=datetime.now(),
                        final_text="Waiting for your approval"))
    s.add_approval(approval("appr_dec", run_id="run_dec", preview=preview))
    local, racers = threading.local(), [pg_like() for _ in range(4)]
    monkeypatch.setattr(api.deps, "get_store", lambda: getattr(local, "store", s))
    barrier, out = threading.Barrier(4), [None] * 4

    def go(i):
        local.store = racers[i]
        barrier.wait(10)
        try:
            out[i] = approvals.decide("appr_dec", True, by=f"t{i}")
        except HTTPException as e:
            out[i] = e.status_code
    ts = [threading.Thread(target=go, args=(i,)) for i in range(4)]
    [t.start() for t in ts]
    [t.join(60) for t in ts]
    winners = [o for o in out if isinstance(o, dict)]
    assert len(winners) == 1 and out.count(409) == 3, out
    assert winners[0]["sent"] == {"dry_run": True}
    assert len([e for e in whatsapp.transport_log() if e.get("body") == preview]) == 1
    fresh = pg_like()
    assert fresh.get_approval("appr_dec").delivery_status == DeliveryStatus.dry_run
    assert next(r for r in fresh.list_runs() if r.id == "run_dec").status == "done"
    assert len(events) == 1
    whatsapp._clear_transport_log()
