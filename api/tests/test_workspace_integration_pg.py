"""Batch 5.3c.1: the production request-to-database path against a REAL database. OWNER: Tarang.

OPT-IN, exactly like the 5.2 / 5.3a suites (same validated targets, same fixtures, reused from test_workspace_storage_pg):
  * TEST_POSTGRES_URL (127.0.0.1/localhost:55432, database and user udyog_poc, validated before any connection)
    enables the DIRECT target;
  * TEST_PGBOUNCER_ENABLED=1 additionally enables the POOLED targets (the 5.2b aliases, identity-verified against the
    direct database before any pooled write).
Never DATABASE_URL, .env or any provider; the local store is tripwired so it can never be the hosted fallback.

System under test, all PRODUCTION code: api.workspace_context (WorkspaceContextMiddleware, HostedRuntime, open_scope,
SqlStoreResolver, verify_workspace_complete, the scope ContextVar), api.deps.get_store, api.main (the real app and its
real route handlers), api.approvals routes, SqlStore.for_workspace, api.workspace_storage (provision_workspace_schema,
make_runtime_engine, make_admin_engine, SharedEngines).
Test doubles, and only these: a token -> workspace MembershipResolver (5.4 authentication stands in) and a dict
WorkspaceDirectory (the 5.4/5.5 control plane stands in). Neither accepts a schema name from the client: a directory
record holds a WorkspaceSchema created by the test's tracker. A fixed date (2026-12-05) is patched into the two route
modules' _today() for these tests only, so seed and fixture validity periods give deterministic results.

Coverage kinds, never conflated:
  direct  the runtime engine logs in as a disposable RESTRICTED role (real authentication, real privileges);
  pooled  runtime engines log in through PgBouncer as the bootstrap role and run every transaction under
          SET LOCAL ROLE <restricted role> (SIMULATED privileges). This does NOT prove that a restricted role can
          authenticate through PgBouncer (planned as experiment 5.3c.3).
Provisioning and every deliberate schema damage run on the direct bootstrap/admin engines, never on a runtime engine.
"""
from __future__ import annotations

import asyncio
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from fastapi import BackgroundTasks, FastAPI
from fastapi.concurrency import run_in_threadpool
from fastapi.testclient import TestClient
from sqlalchemy import CheckConstraint, event, text

import api.store_sql as sq
import api.workspace_context as wc
import api.workspace_storage as wsg
from api import approvals, deps, main, manual, whatsapp
from api.store_sql import SEED, SqlStore, WorkspaceSchema
from api.tests import workspace_poc as poc
from api.tests.test_workspace_context import DictDirectory, TokenMembership
# the accepted 5.3a environments (module-scoped here: this module gets its own restricted role and tracker)
from api.tests.test_workspace_storage_pg import direct_env, pg, pooled_env  # noqa: F401
from shared.models import (AgentRun, AgentStep, ApprovalRequest, ApprovalStatus, DeliveryStatus, Enquiry, Party,
                           PartyType, Rate, StepType)

pytestmark = pytest.mark.skipif(not (__import__("os").environ.get(poc.ENV_VAR) or "").strip(),
                                reason="opt-in: needs TEST_POSTGRES_URL (and TEST_PGBOUNCER_ENABLED=1 for pooled)")

TODAY = date(2026, 12, 5)  # scoped to these tests: seed rates s_sharma/s_far/s_jindal valid, s_gupta stale
OWNER = {"A": "910000001111", "B": "910000002222"}
GLOBAL_OWNER = "910000009999"
TOKENS = {"token-a": "wsA", "token-b": "wsB", "token-off": "wsOff", "token-broken": "wsBroken",
          "token-ghost": "wsGhost"}
HDR = {k: {"Authorization": f"Bearer token-{k.lower()}"} for k in ("A", "B")}
_SEED_PARTIES = __import__("json").loads(SEED.read_text(encoding="utf-8"))["parties"]
SEED_PARTY_IDS = [p["id"] for p in _SEED_PARTIES]
SEED_PARTY_NAMES = {p["id"]: p["name"] for p in _SEED_PARTIES}
_NUMBER = re.compile(r"-?\d+(\.\d+)?")


def _norm(x):
    """JSON with every numeric string compared as a number ("84.2" == "84.20"): a database round trip may keep a
    column's scale; the value must not change."""
    if isinstance(x, dict):
        return {k: _norm(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_norm(v) for v in x]
    if isinstance(x, str) and _NUMBER.fullmatch(x):
        return Decimal(x).normalize()
    return x

# Per-workspace fixture values: identical identifiers, distinct values. Every expectation below is built from THIS
# table (or from an in-memory oracle fed the same inputs), never from what the API or the store returned.
SPEC = {
    "A": dict(party_name="Alpha Steel Traders", fx_rate=Decimal("80.00"), qty=100, buyer_price=Decimal("150"),
              floor=Decimal("0.15"), outbox=["owner note A1", "owner note A2"], steps=["A step 0", "A step 1"],
              quote_price="160", quote_until="2026-12-20", quote_status="pending_approval", extra=False),
    "B": dict(party_name="Beta Metal Works", fx_rate=Decimal("95.00"), qty=250, buyer_price=None,
              floor=Decimal("0.18"), outbox=["owner note B1", "owner note B2", "owner note B3"],
              steps=["B step 0", "B step 1", "B step 2"], quote_price="175", quote_until="2026-12-01",
              quote_status="expired", extra=True),
}
T0 = datetime(2026, 12, 4, 9, 0)


# ================================================================ workspace data (setup only, never the SUT)
def _fill(store, w: str) -> None:
    """Writes one workspace's fixture data through the production SqlStore on the RUNTIME engine (restricted role:
    SELECT/INSERT/UPDATE only). The one non-protocol write is a party row, inserted on the store's own mapped write
    connection (the AgentStore protocol has no add_party)."""
    sp = SPEC[w]
    with store._write() as c:
        c.execute(sq.parties.insert().values(**sq._values(Party(
            id="p_ws", name=sp["party_name"], type=PartyType.supplier, phone="910000000" + ("101" if w == "A" else "202"),
            reliability=Decimal("70") if w == "A" else Decimal("40")))))
    if sp["floor"] != Decimal("0.15"):
        store.save_settings(store.settings().model_copy(update={"floor_pct": sp["floor"]}))
    store.add_rate(Rate(id="rate_fx", party_id="s_new", material="MS angle", rate_per_kg_ex_gst=sp["fx_rate"],
                        gst_pct=Decimal("18"), basis="delivered", quoted_on=date(2026, 12, 1),
                        valid_until=date(2026, 12, 20), is_firm=True, confirmed_by_owner=True))
    store.add_enquiry(Enquiry(id="enq_1", buyer_id="b_auto", product="steel bracket", qty=sp["qty"], place="Ludhiana",
                              freight_payer="buyer", buyer_price=sp["buyer_price"], created_at=T0))
    if sp["extra"]:  # identifiers that exist ONLY in B
        store.add_rate(Rate(id="rate_old", party_id="s_far", material="MS angle", rate_per_kg_ex_gst=Decimal("70"),
                            gst_pct=Decimal("18"), basis="delivered", quoted_on=date(2026, 11, 20),
                            valid_until=date(2026, 11, 30), is_firm=True, confirmed_by_owner=True))
        store.add_enquiry(Enquiry(id="enq_only_b", buyer_id="b_auto", product="steel bracket", qty=7, place="Pune",
                                  freight_payer="buyer", created_at=datetime(2026, 12, 4, 10, 0)))
        store.save_run(AgentRun(id="run_only_b", event_id="ev_only_b", status="done", started_at=T0))
        store.add_step(AgentStep(run_id="run_only_b", idx=0, type=StepType.final, summary="only in B", at=T0))
    out = main.recost_enquiries(store, ["enq_1"], TODAY)  # the agent's own cost_enquiry tool, no LLM
    assert out["failed"] == {} and set(out["results"]) == {"enq_1"}, out["failed"]
    store.save_result(out["results"]["enq_1"])
    store.save_run(AgentRun(id="run_1", event_id=f"ev_{w}", status="done", started_at=T0, final_text=f"done {w}"))
    for i, summary in enumerate(sp["steps"]):
        store.add_step(AgentStep(run_id="run_1", idx=i, type=StepType.tool_call, summary=summary, at=T0))
    for m in sp["outbox"]:
        store.outbox_owner(m, "run_1")
    _approval(store, "appr_q", "run_1", "send_quote", {"enquiry_id": "enq_1", "price_per_piece": sp["quote_price"],
                                                         "valid_until": sp["quote_until"]}, "b_auto", f"quote {w}")
    _settlement_states(store, w)


def _approval(store, aid, run, action, args, to, preview):
    store.add_approval(ApprovalRequest(id=aid, run_id=run, action=action, args=args, preview_text=preview,
                                       to_party_id=to, created_at=T0))


def _settlement_states(store, w):
    """States settle-on-read or delivery recovery COULD act on: a run still waiting_approval although both its
    approvals are decided (one approved with no delivery record, one approved and stuck in `sending`), and an expired
    pending quote on a second waiting run."""
    store.save_run(AgentRun(id="run_wait", event_id=f"ev_wait_{w}", status="waiting_approval", started_at=T0,
                            final_text=f"Waiting for your approval ({w})."))
    _approval(store, "appr_s1", "run_wait", "request_rates", {"material": "MS angle", "qty_hint": None}, "s_sharma",
              f"rates {w}")
    _approval(store, "appr_s2", "run_wait", "send_quote", {"enquiry_id": "enq_1", "price_per_piece": "170",
                                                           "valid_until": "2026-12-20"}, "b_auto", f"quote2 {w}")
    store.save_run(AgentRun(id="run_wait2", event_id=f"ev_wait2_{w}", status="waiting_approval", started_at=T0))
    _approval(store, "appr_s3", "run_wait2", "send_quote", {"enquiry_id": "enq_1", "price_per_piece": "165",
                                                            "valid_until": "2026-12-02"}, "b_auto", f"quote3 {w}")
    assert store.decide_approval("appr_s1", ApprovalStatus.approved, "owner") is not None
    assert store.decide_approval("appr_s2", ApprovalStatus.approved, "owner") is not None
    assert store.record_delivery("appr_s2", DeliveryStatus.sending)


def _oracle(w: str):
    """The expected costed result and settings for workspace w, computed WITHOUT the database or the API: a seeded
    InMemoryStore given the same inputs, costed by the same engine tool on the same fixed date."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("OWNER_PHONE", OWNER[w])
        mem = deps._seeded_store()
    sp = SPEC[w]
    if sp["floor"] != Decimal("0.15"):
        mem.save_settings(mem.settings().model_copy(update={"floor_pct": sp["floor"]}))
    mem.add_rate(Rate(id="rate_fx", party_id="s_new", material="MS angle", rate_per_kg_ex_gst=sp["fx_rate"],
                      gst_pct=Decimal("18"), basis="delivered", quoted_on=date(2026, 12, 1),
                      valid_until=date(2026, 12, 20), is_firm=True, confirmed_by_owner=True))
    if sp["extra"]:
        mem.add_rate(Rate(id="rate_old", party_id="s_far", material="MS angle", rate_per_kg_ex_gst=Decimal("70"),
                          gst_pct=Decimal("18"), basis="delivered", quoted_on=date(2026, 11, 20),
                          valid_until=date(2026, 11, 30), is_firm=True, confirmed_by_owner=True))
    mem.add_enquiry(Enquiry(id="enq_1", buyer_id="b_auto", product="steel bracket", qty=sp["qty"], place="Ludhiana",
                            freight_payer="buyer", buyer_price=sp["buyer_price"], created_at=T0))
    out = main.recost_enquiries(mem, ["enq_1"], TODAY)
    assert out["failed"] == {}
    return out["results"]["enq_1"], mem.settings()


# ================================================================ per-environment workspaces (tracked, provisioned once)
_PAIRS: dict = {}


def _provision(pg_, *, seed=True) -> WorkspaceSchema:
    ws = WorkspaceSchema(pg_.tracker.new_schema())  # generated + recorded by the tracker; dropped by env cleanup
    wsg.provision_workspace_schema(pg_.admin, ws, runtime_role=pg_.role, seed_path=SEED if seed else None)
    return ws


def _pair(pg_) -> SimpleNamespace:
    """Two complete workspaces (A, B) and one deliberately EMPTY schema, per environment (direct and pooled have
    different restricted roles, so different grants). Pooled runtimes share the pooled environment's workspaces."""
    key = id(pg_.env)
    got = _PAIRS.get(key)
    if got is not None and got.env is pg_.env:
        return got
    a, b = _provision(pg_), _provision(pg_)
    for w, ws in (("A", a), ("B", b)):
        _fill(SqlStore.for_workspace(pg_.runtime, ws, owner_phone=OWNER[w]), w)
    broken = WorkspaceSchema(pg_.tracker.new_schema())
    with pg_.engine.begin() as c:  # bootstrap direct engine, tracked name: an existing schema with no tables
        c.execute(text(f"CREATE SCHEMA {poc.quote_ident(broken.name)}"))
    got = _PAIRS[key] = SimpleNamespace(env=pg_.env, A=a, B=b, broken=broken)
    return got


def _records(pair) -> dict:
    cfg = lambda w: wc.WorkspaceConfig(owner_phone=OWNER[w], unit_name=f"Unit {w}")  # noqa: E731
    return {"wsA": wc.WorkspaceRecord("wsA", pair.A, cfg("A")),
            "wsB": wc.WorkspaceRecord("wsB", pair.B, cfg("B")),
            "wsOff": wc.WorkspaceRecord("wsOff", pair.A, cfg("A"), state="suspended"),
            "wsBroken": wc.WorkspaceRecord("wsBroken", pair.broken, cfg("A"))}


# ================================================================ statement and connection audits
_MUTATING = re.compile(r"\b(INSERT|UPDATE|DELETE|MERGE|TRUNCATE|NEXTVAL|SETVAL|COPY|CALL|DO|LOCK)\b")
_ROW_LOCK = re.compile(r"\bFOR (NO KEY UPDATE|UPDATE|KEY SHARE|SHARE)\b")
_CATALOGUE = re.compile(r"\b(PG_CATALOG|INFORMATION_SCHEMA|PG_NAMESPACE|PG_CLASS|PG_ATTRIBUTE|PG_CONSTRAINT|"
                        r"PG_TYPE|PG_INDEX|PG_DESCRIPTION|VERSION\(\)|CURRENT_SCHEMA|STANDARD_CONFORMING_STRINGS)\b")


def classify_business(sql: str) -> str:
    """'transaction' (BEGIN/COMMIT/ROLLBACK/SAVEPOINT/RELEASE, SET LOCAL ROLE of the pooled role simulation),
    'catalogue' (read-only catalogue inspection and dialect probes), 'read' (a plain SELECT), 'lock' (SELECT ... FOR
    UPDATE/SHARE), or 'mutation' (anything else, including data-modifying CTEs and sequence calls). Conservative: an
    unknown statement is a mutation. Never stores the statement text."""
    kinds = []
    for _raw, masked in poc._Scan.statements(sql or ""):
        norm = " ".join(masked.split()).upper()
        first = norm.split()[0] if norm else ""
        if first in ("BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE") or norm.startswith("SET LOCAL ROLE "):
            kinds.append("transaction")
        elif first in ("SELECT", "WITH", "SHOW"):
            if _ROW_LOCK.search(norm):
                kinds.append("lock")
            elif _MUTATING.search(norm.replace("FOR UPDATE", "")):
                kinds.append("mutation")
            else:
                kinds.append("catalogue" if _CATALOGUE.search(norm) or first == "SHOW" else "read")
        else:
            kinds.append("mutation")
    order = ("mutation", "lock", "read", "catalogue", "transaction")
    return min(kinds, key=order.index) if kinds else "transaction"


class Audit:
    """Attached to one runtime engine for one test: statement kinds (no text, no parameters) and the number of
    connections checked out right now (pool checkout/checkin, also fired by NullPool)."""

    def __init__(self, engine):
        self.engine, self.kinds, self.out, self.peak, self._lock = engine, [], 0, 0, threading.Lock()

    def _stmt(self, _c, _cur, statement, _p, _ctx, _many):
        k = classify_business(statement)
        with self._lock:
            self.kinds.append(k)

    def _checkout(self, *_a):
        with self._lock:
            self.out += 1
            self.peak = max(self.peak, self.out)

    def _checkin(self, *_a):
        with self._lock:
            self.out -= 1

    def __enter__(self):
        self._pool = self.engine.pool  # dispose() replaces engine.pool: remove from the pool we listened to
        event.listen(self.engine, "before_cursor_execute", self._stmt)
        event.listen(self._pool, "checkout", self._checkout)
        event.listen(self._pool, "checkin", self._checkin)
        return self

    def __exit__(self, *_exc):
        event.remove(self.engine, "before_cursor_execute", self._stmt)
        for name, fn in (("checkout", self._checkout), ("checkin", self._checkin)):
            if event.contains(self._pool, name, fn):
                event.remove(self._pool, name, fn)

    def count(self, kind):
        with self._lock:
            return self.kinds.count(kind)

    def reset(self):
        with self._lock:
            self.kinds.clear()


def _snapshots(pg_, pair) -> dict:
    return {w: poc.snapshot(pg_.engine, getattr(pair, w).name) for w in ("A", "B")}  # bootstrap engine, read-only


# ================================================================ the hosted application under test
def _tripwires(mp):
    def boom(what):
        def f(*_a, **_kw):
            raise AssertionError(f"reached during a hosted integration test: {what}")
        return f
    mp.setattr(deps, "_open_store", boom("the local store"))  # never the hosted fallback
    mp.setattr(deps, "run_agent", boom("agent execution"))
    mp.setattr(whatsapp, "_send", boom("WhatsApp delivery"))
    mp.setattr(httpx.HTTPTransport, "handle_request", boom("an outbound HTTP request"))
    mp.setattr(httpx.AsyncHTTPTransport, "handle_async_request", boom("an outbound HTTP request"))
    for fn in ("settle_run", "_settle_quietly", "decide"):
        mp.setattr(approvals, fn, boom(f"approvals.{fn}"))
    for fn in ("contact_for", "bind", "click_to_chat_url"):
        mp.setattr(manual, fn, boom(f"manual.{fn}"))
    mp.setattr(whatsapp, "decide_rate", boom("rate decision"))


def _hosted_env(mp):
    mp.setenv(wc.MODE_ENV, "hosted")
    mp.setenv("OWNER_PHONE", GLOBAL_OWNER)
    mp.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)  # test-only, restored by monkeypatch; normal startup refuses
    mp.setattr(main, "_today", lambda: TODAY)
    mp.setattr(approvals, "_today", lambda: TODAY)
    _tripwires(mp)


@pytest.fixture
def hosted(pg, monkeypatch):
    """The REAL api.main app, hosted, on this environment's PRODUCTION runtime engine. The runtime owns no engines
    (the environment fixture owns and disposes them), so closing it never disposes a shared engine."""
    pair = _pair(pg)
    deps.close_store()  # a local store left by another suite in this session; hosted must never reopen it
    assert wc.active_runtime(main.app) is None and deps._store is None
    _hosted_env(monkeypatch)
    directory = DictDirectory(_records(pair))
    membership = TokenMembership(TOKENS)
    resolver = wc.SqlStoreResolver(pg.runtime)
    runtime = wc.HostedRuntime(membership=membership, directory=directory, stores=resolver)
    wc.activate_hosted(main.app, runtime)
    try:
        with Audit(pg.runtime) as audit:
            yield SimpleNamespace(pg=pg, pair=pair, runtime=runtime, directory=directory, resolver=resolver,
                                  audit=audit, client=TestClient(main.app, raise_server_exceptions=False))
    finally:
        wc.deactivate_hosted(main.app)
        runtime.close()
    assert deps._store is None and wc.current_scope() is None
    assert audit.out == 0, "a request left a runtime connection checked out"


# ================================================================ D: real workspace completeness
def _check_name(table) -> str:
    return next(c.name for c in table.constraints if isinstance(c, CheckConstraint))


def _damaged(pg_, case: str) -> WorkspaceSchema:
    """A tracked disposable workspace in the requested state; damage is done on the bootstrap direct engine."""
    if case == "nonexistent":
        return WorkspaceSchema(pg_.tracker.new_schema())  # tracked name, never created
    if case == "empty":
        ws = WorkspaceSchema(pg_.tracker.new_schema())
        with pg_.engine.begin() as c:
            c.execute(text(f"CREATE SCHEMA {poc.quote_ident(ws.name)}"))
        return ws
    ws = _provision(pg_, seed=False)
    q = poc.quote_ident(ws.name)
    ddl = {"missing_table": f"DROP TABLE {q}.approval_deliveries",
           "missing_column": f"ALTER TABLE {q}.agent_runs DROP COLUMN final_text",
           "missing_check": f"ALTER TABLE {q}.rates DROP CONSTRAINT {poc.quote_ident(_check_name(sq.rates))}"}
    if case in ddl:
        with pg_.engine.begin() as c:
            c.execute(text(ddl[case]))
    else:
        assert case == "complete"
    return ws


def _catalogue_facts(pg_, ws: WorkspaceSchema) -> tuple:
    with pg_.engine.connect() as c:
        exists = c.execute(text("SELECT count(*) FROM pg_namespace WHERE nspname = :n"), {"n": ws.name}).scalar()
        tables = c.execute(text("SELECT count(*) FROM pg_tables WHERE schemaname = :n"), {"n": ws.name}).scalar()
        cols = c.execute(text("SELECT count(*) FROM information_schema.columns WHERE table_schema = :n"),
                         {"n": ws.name}).scalar()
        checks = c.execute(text("SELECT count(*) FROM pg_constraint k JOIN pg_namespace n ON n.oid = k.connamespace "
                                "WHERE n.nspname = :n AND k.contype = 'c'"), {"n": ws.name}).scalar()
    return exists, tables, cols, checks


INCOMPLETE = ["nonexistent", "empty", "missing_table", "missing_column", "missing_check"]
TARGETS_DB = ["direct", "four"]


@pytest.mark.parametrize("pg", TARGETS_DB, indirect=True)
@pytest.mark.parametrize("case", INCOMPLETE)
def test_i_d_incomplete_or_incompatible_workspaces_are_refused_and_never_changed(pg, case):
    ws = _damaged(pg, case)
    try:
        before = _catalogue_facts(pg, ws)
        resolver = wc.SqlStoreResolver(pg.runtime)  # production default: verify_workspace_complete
        rec = wc.WorkspaceRecord("wsX", ws, wc.WorkspaceConfig(owner_phone=OWNER["A"]))
        with Audit(pg.runtime) as audit:
            for _ in range(2):  # a refusal is never cached as verified
                with pytest.raises(wc.WorkspaceUnavailable) as e:
                    resolver.store_for(rec)
                assert ws.name not in str(e.value)
        assert audit.count("mutation") == 0 and audit.count("lock") == 0 and audit.count("catalogue") > 0
        assert audit.out == 0 and ws not in resolver._verified
        assert _catalogue_facts(pg, ws) == before  # nothing created, initialised, seeded or repaired
    finally:
        pg.tracker.drop_schema(ws.name)


@pytest.mark.parametrize("pg", TARGETS_DB, indirect=True)
def test_i_d_another_complete_workspace_does_not_satisfy_the_requested_one(pg):
    pair = _pair(pg)  # A and B are complete
    resolver = wc.SqlStoreResolver(pg.runtime)
    with pytest.raises(wc.WorkspaceUnavailable):
        resolver.store_for(wc.WorkspaceRecord("wsBroken", pair.broken, wc.WorkspaceConfig()))
    s = resolver.store_for(wc.WorkspaceRecord("wsA", pair.A, wc.WorkspaceConfig(owner_phone=OWNER["A"])))
    assert s.workspace == pair.A and pair.broken not in resolver._verified
    assert _catalogue_facts(pg, pair.broken)[1:] == (0, 0, 0)


@pytest.mark.parametrize("pg", TARGETS_DB, indirect=True)
def test_i_d_a_refused_workspace_is_rechecked_and_accepted_once_it_really_exists(pg):
    """Failure is not cached: the same name, refused while absent, is accepted after the ADMIN provisions it (never
    by resolution), and the successful verification is then cached (documented limitation until migrations)."""
    name = pg.tracker.new_schema()
    ws = WorkspaceSchema(name)
    rec = wc.WorkspaceRecord("wsLate", ws, wc.WorkspaceConfig(owner_phone=OWNER["B"]))
    resolver = wc.SqlStoreResolver(pg.runtime)
    try:
        with pytest.raises(wc.WorkspaceUnavailable):
            resolver.store_for(rec)
        assert _catalogue_facts(pg, ws)[0] == 0  # resolution did not create it
        wsg.provision_workspace_schema(pg.admin, ws, runtime_role=pg.role, seed_path=SEED)
        with Audit(pg.runtime) as audit:
            first = resolver.store_for(rec)
            n_first = len(audit.kinds)
            second = resolver.store_for(rec)
            assert len(audit.kinds) == n_first  # the cached success issues no further catalogue statements
        assert n_first > 0 and audit.count("mutation") == 0
        assert first is not second and first.engine is second.engine is pg.runtime
        assert [p.id for p in second.list_parties()] == SEED_PARTY_IDS and second.settings().owner_phone == OWNER["B"]
    finally:
        pg.tracker.drop_schema(name)


def test_i_d_the_genuine_restricted_login_performs_the_catalogue_inspection(direct_env):
    """DIRECT only: a real authenticated restricted login (not a simulation) can read what verification needs."""
    pg_ = SimpleNamespace(env=direct_env, kind="direct", runtime=direct_env.runtimes["main"], engine=direct_env.probe,
                          admin=direct_env.admin, tracker=direct_env.tracker, role=direct_env.role)
    pair = _pair(pg_)
    with pg_.runtime.connect() as c:
        su, cu = c.execute(text("SELECT session_user::text, current_user::text")).one()
    assert su == cu == direct_env.role
    wc.verify_workspace_complete(pg_.runtime, pair.A)
    with pytest.raises(wc.WorkspaceUnavailable):
        wc.verify_workspace_complete(pg_.runtime, pair.broken)


def test_i_d_completeness_is_not_a_migration_system():
    """Recorded, not exercised: verify_workspace_complete only refuses; nothing versions, upgrades or re-checks a
    workspace after its first successful verification in a process."""
    assert "KNOWN LIMITATION" in wc.SqlStoreResolver.__doc__ and "migration" in wc.SqlStoreResolver.__doc__
    assert "never creates, initialises, seeds, repairs or migrates" in wc.verify_workspace_complete.__doc__


# ================================================================ E: every allowlisted route on real workspaces
def _expected_quotes(w):
    sp, out = SPEC[w], {}
    out["appr_q"] = (sp["quote_status"], sp["quote_price"], sp["qty"], sp["quote_until"])
    out["appr_s2"] = ("approved", "170", sp["qty"], "2026-12-20")
    out["appr_s3"] = ("expired", "165", sp["qty"], "2026-12-02")
    return out


@pytest.mark.parametrize("pg", TARGETS_DB, indirect=True)
def test_i_e_all_thirteen_routes_return_each_workspaces_own_data(hosted):
    c = hosted.client
    assert c.get("/health").json()["ok"] is True
    for w in ("A", "B"):
        h, sp, other = HDR[w], SPEC[w], SPEC["B" if w == "A" else "A"]
        expected_result, expected_settings = _oracle(w)

        parties = {p["id"]: p for p in c.get("/parties", headers=h).json()}
        assert list(parties) == SEED_PARTY_IDS + ["p_ws"]
        assert parties["p_ws"]["name"] == sp["party_name"] and "phone" not in parties["p_ws"]

        rates = {r["id"]: r for r in c.get("/rates", headers=h).json()}
        assert Decimal(rates["rate_fx"]["rate_per_kg_ex_gst"]) == sp["fx_rate"]
        assert rates["rate_fx"]["stale"] is False and rates["rate_fx"]["party_name"] == SEED_PARTY_NAMES["s_new"]
        assert ("rate_old" in rates) is sp["extra"]
        if sp["extra"]:
            assert rates["rate_old"]["stale"] is True

        enqs = c.get("/enquiries", headers=h).json()
        assert [e["id"] for e in enqs] == (["enq_only_b", "enq_1"] if sp["extra"] else ["enq_1"])
        assert next(e for e in enqs if e["id"] == "enq_1")["qty"] == sp["qty"]

        res = c.get("/enquiries/enq_1/result", headers=h)
        assert res.status_code == 200
        body, exp = res.json(), expected_result.model_dump(mode="json")
        for k in ("enquiry_id", "expected_cost", "worst_cost", "best_supplier_id", "best_transporter_id",
                  "price_points", "light_at_buyer_price", "breakdown"):
            assert _norm(body[k]) == _norm(exp[k]), (w, k)
        assert Decimal(body["walk_away"]) == expected_result.walk_away
        assert (body["best_supplier_id"] == "s_new") is (w == "A")  # A's cheap fixture rate wins; B's 95.00 does not

        price = c.get("/enquiries/enq_1/price?p=150", headers=h)
        assert price.status_code == 200
        from engine import price_check
        assert _norm(price.json()) == _norm(price_check(expected_result, Decimal("150"),
                                                        expected_settings).model_dump(mode="json"))

        runs = {r["id"]: r for r in c.get("/runs", headers=h).json()}
        assert set(runs) == {"run_1", "run_wait", "run_wait2"} | ({"run_only_b"} if sp["extra"] else set())
        assert runs["run_1"]["event_id"] == f"ev_{w}" and runs["run_1"]["final_text"] == f"done {w}"
        assert [s["summary"] for s in c.get("/runs/run_1/steps", headers=h).json()] == sp["steps"]

        assert c.get("/owner/outbox", headers=h).json() == sp["outbox"]

        st = c.get("/settings", headers=h).json()
        assert st["owner_phone"] == whatsapp.mask_phone(OWNER[w]) != whatsapp.mask_phone(GLOBAL_OWNER)
        assert Decimal(st["floor_pct"]) == sp["floor"] != other["floor"]

        alert_ids = {a["id"] for a in c.get("/alerts", headers=h).json()}
        assert ("stale_rate:rate_old" in alert_ids) is sp["extra"]

        pending = c.get("/approvals", headers=h).json()
        assert [(a["id"], a["preview_text"]) for a in pending] == [("appr_q", f"quote {w}"), ("appr_s3", f"quote3 {w}")]
        approved = {a["id"]: a["delivery_status"] for a in c.get("/approvals?status=approved", headers=h).json()}
        assert approved == {"appr_s1": None, "appr_s2": "sending"}

        quotes = {q["id"]: (q["status"], Decimal(str(q["price_per_piece"])), q["qty"], q["valid_until"])
                  for q in c.get("/quotes", headers=h).json()}
        assert quotes == {k: (s, Decimal(p), q, u) for k, (s, p, q, u) in _expected_quotes(w).items()}
    assert hosted.audit.count("mutation") == 0 and hosted.audit.count("lock") == 0


@pytest.mark.parametrize("pg", TARGETS_DB, indirect=True)
def test_i_e_identifiers_present_only_in_the_other_workspace_are_not_found(hosted):
    c, a = hosted.client, HDR["A"]
    assert c.get("/enquiries/enq_only_b/result", headers=a).status_code == 404
    assert c.get("/enquiries/enq_only_b/price?p=100", headers=a).status_code == 404
    assert c.get("/runs/run_only_b/steps", headers=a).json() == []
    assert "rate_old" not in {r["id"] for r in c.get("/rates", headers=a).json()}
    assert c.get("/enquiries/enq_only_b/result", headers=HDR["B"]).status_code == 409  # exists in B, not costed
    assert [s["summary"] for s in c.get("/runs/run_only_b/steps", headers=HDR["B"]).json()] == ["only in B"]


@pytest.mark.parametrize("pg", TARGETS_DB, indirect=True)
def test_i_e_refused_and_misleading_workspace_references_fail_closed(hosted):
    c = hosted.client
    b_schema = hosted.pair.B.name
    hosted.audit.reset()
    for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": "Bearer token-ghost"},
                    {"Authorization": "Bearer token-off"}, {"X-Workspace-Id": "wsB", "Cookie": f"schema={b_schema}"}):
        r = c.get(f"/owner/outbox?workspace=wsB&schema={b_schema}", headers=headers)
        assert r.status_code == 403 and r.json() == {"detail": wc.ACCESS_REFUSED}, headers
    assert hosted.audit.kinds == []  # refused before any database statement
    r = c.get(f"/owner/outbox?workspace=wsB&schema={b_schema}",
              headers={**HDR["A"], "X-Workspace-Id": "wsB", "X-Schema": b_schema, "Cookie": "workspace=wsB"})
    assert r.status_code == 200 and r.json() == SPEC["A"]["outbox"]  # authenticated as A: A, whatever else is sent
    r = c.get("/owner/outbox", headers={"Authorization": "Bearer token-broken"})
    assert r.status_code == 503 and r.json() == {"detail": wc.WORKSPACE_UNAVAILABLE}
    hosted.directory.records["wsA"] = hosted.directory.records["wsB"]  # a faulty directory: mismatched record
    r = c.get("/owner/outbox", headers=HDR["A"])
    assert r.status_code == 403
    assert hosted.audit.count("mutation") == 0


def test_i_e_hosted_requests_without_an_initialised_runtime_fail_closed(direct_env, monkeypatch):
    _hosted_env(monkeypatch)
    runtime_engine = direct_env.runtimes["main"]
    c = TestClient(main.app, raise_server_exceptions=False)
    with Audit(runtime_engine) as audit:
        for path in ("/health", "/parties", "/owner/outbox", "/settings"):
            r = c.get(path, headers=HDR["A"])
            assert r.status_code == 503 and r.json() == {"detail": wc.UNAVAILABLE}
    assert audit.kinds == [] and deps._store is None
    with pytest.raises(wc.HostedModeUnavailable):  # normal startup still refuses hosted mode, gate patched or not
        with TestClient(main.app):
            pass


# ================================================================ F: read-only routes, settlement-capable data
ROUTE_PATHS = ["/health", "/rates", "/parties", "/enquiries", "/enquiries/enq_1/result", "/enquiries/enq_1/price?p=150",
               "/runs", "/runs/run_wait/steps", "/runs/run_wait2/steps", "/owner/outbox", "/settings", "/alerts",
               "/approvals", "/approvals?status=approved", "/quotes"]
UNSAFE = [("POST", "/approvals/appr_s3/decide", {"approved": True}),
          ("POST", "/approvals/appr_s1/decide", {"approved": False}),
          ("POST", "/approvals/appr_s2/whatsapp-link", {}), ("POST", "/approvals/appr_s2/manual-sent", {}),
          ("POST", "/rates/rate_fx/confirm", {}), ("POST", "/rates/rate_fx/reject", {}),
          ("POST", "/enquiries", {"product": "steel bracket", "qty": 5, "place": "X", "freight_payer": "buyer"}),
          ("PUT", "/settings", {"floor_pct": "0.30"}), ("GET", "/market", None), ("GET", "/capabilities", None),
          ("POST", "/simulate/message", {"from_phone": OWNER["A"], "text": "hi"}),
          ("POST", "/simulate/button", {"from_phone": OWNER["A"], "button_id": "approve:appr_s3"}),
          ("GET", "/simulate/outbox", None), ("GET", "/webhook/whatsapp", None), ("POST", "/webhook/whatsapp", {}),
          ("POST", "/assisted/import", {}), ("POST", "/owner/instruction", {})]


@pytest.mark.parametrize("pg", TARGETS_DB, indirect=True)
def test_i_f_retained_routes_leave_settlement_capable_state_unchanged(hosted):
    before = _snapshots(hosted.pg, hosted.pair)
    hosted.audit.reset()
    for w in ("A", "B"):
        for path in ROUTE_PATHS:
            r = hosted.client.get(path, headers=HDR[w])
            assert r.status_code == 200, (w, path, r.status_code)
    reads, catalogue = hosted.audit.count("read"), hosted.audit.count("catalogue")
    assert hosted.audit.count("mutation") == 0 and hosted.audit.count("lock") == 0
    assert reads >= 2 * (len(ROUTE_PATHS) - 1) and catalogue > 0  # really read; catalogue = first-use verification
    assert _snapshots(hosted.pg, hosted.pair) == before  # every row of every table, both workspaces
    runs = {r["id"]: r for r in hosted.client.get("/runs", headers=HDR["A"]).json()}
    assert runs["run_wait"]["status"] == runs["run_wait2"]["status"] == "waiting_approval"
    assert runs["run_wait"]["final_text"] == "Waiting for your approval (A)."  # not settled or reconciled on read


@pytest.mark.parametrize("pg", TARGETS_DB, indirect=True)
def test_i_f_unsafe_operations_are_refused_before_any_database_or_side_effect(hosted):
    before = _snapshots(hosted.pg, hosted.pair)
    hosted.audit.reset()
    for method, path, body in UNSAFE:
        r = hosted.client.request(method, path, headers=HDR["A"], json=body)
        assert r.status_code == 403 and r.json() == {"detail": wc.NOT_IN_HOSTED}, (method, path)
    assert hosted.audit.kinds == [] and hosted.audit.peak == 0  # not even membership-to-store resolution ran
    assert hosted.directory.lookups == []
    assert _snapshots(hosted.pg, hosted.pair) == before


# ================================================================ G: concurrency, cleanup, lifecycle
PROBE_ROUTES = wc.compile_routes([("GET", r"/probe/[a-z_]+", True)])


def _probe_app(audit: Audit, later: list, worker: ThreadPoolExecutor | None = None):
    app = FastAPI()
    app.add_middleware(wc.WorkspaceContextMiddleware, routes=PROBE_ROUTES)
    wc.register_error_handlers(app)

    def snapshot_in_request():
        scope = wc.require_scope()  # the production ContextVar, as set by the production middleware
        s1 = deps.get_store()
        name = next(p.name for p in s1.list_parties() if p.id == "p_ws")
        between = audit.out  # sequential tests: this request holds no connection between operations
        s2 = deps.get_store()
        return {"same": s1 is s2, "name": name, "outbox": s2.owner_messages(), "between": between,
                "qty": s2.get_enquiry("enq_1").qty,  # an identifier present in BOTH schemas
                "owner": wc.current_config().owner_phone, "workspace": scope.workspace_id,
                "thread": threading.get_ident()}

    @app.get("/probe/sync")
    def sync_route():
        return snapshot_in_request()

    @app.get("/probe/async")
    async def async_route():
        return await run_in_threadpool(snapshot_in_request)

    @app.get("/probe/worker")
    async def worker_route():
        """Hands the operation to the test's ONE dedicated worker thread through the production explicit hand-off
        (wc.bind_to_current_context, a copy of this request's context). The worker thread's own context is never
        modified, so nothing can carry over to the next operation it runs."""
        assert worker is not None, "this probe app was built without a dedicated worker"
        fut = worker.submit(wc.bind_to_current_context(snapshot_in_request))
        return await asyncio.wait_for(asyncio.wrap_future(fut), 60)

    @app.get("/probe/background")
    def background_route(tasks: BackgroundTasks):
        tasks.add_task(lambda: later.append(("background", deps.get_store().owner_messages()[0])))
        return {"ok": True}

    @app.get("/probe/detached")
    def detached_route():
        out = []

        def plain():
            try:
                deps.get_store()
                out.append("store")
            except wc.WorkspaceContextMissing:
                out.append("missing")
        t = threading.Thread(target=plain)
        t.start()
        t.join(10)
        later.append(("bound", wc.bind_to_current_context(lambda: deps.get_store().owner_messages())))
        return {"plain_thread": out}

    @app.get("/probe/boom")
    def boom_route():
        deps.get_store().owner_messages()
        raise RuntimeError("route failure after a real read")

    return app


@pytest.fixture
def probe(pg, monkeypatch):
    pair = _pair(pg)
    _hosted_env(monkeypatch)
    later: list = []
    resolver = wc.SqlStoreResolver(pg.runtime)
    runtime = wc.HostedRuntime(membership=TokenMembership(TOKENS), directory=DictDirectory(_records(pair)),
                               stores=resolver)
    worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="i53c1-worker")  # exactly ONE thread, ever
    try:
        with Audit(pg.runtime) as audit:
            app = _probe_app(audit, later, worker)
            wc.activate_hosted(app, runtime)
            try:
                # `with`: ONE blocking portal = one event loop (and one AnyIO thread pool) for the whole test.
                # Without it TestClient starts a new event loop per request (starlette testclient._portal_factory).
                with TestClient(app, raise_server_exceptions=False) as client:
                    yield SimpleNamespace(pg=pg, app=app, runtime=runtime, audit=audit, later=later,
                                          client=client, worker=worker)
            finally:
                wc.deactivate_hosted(app)
                runtime.close()
    finally:
        # NOT guaranteed to be bounded: shutdown(wait=True) waits for any outstanding submitted operation.
        # Connection establishment (connect_timeout), SQLAlchemy pool checkout (pool_timeout) and PgBouncer queueing
        # (query_wait_timeout) have configured limits, but nothing bounds a database statement once it is executing
        # (no statement_timeout, no client-side read timeout) or a request as a whole. Cancelling an asynchronous
        # waiter (asyncio.wait_for, task cancellation) does not stop synchronous database work already running in a
        # thread. AnyIO's default cancellation shielding can delay cancellation until the worker finishes, but direct
        # asyncio task cancellation can behave differently. Cancellation alone does not prove worker completion.
        # Worker tracking (workspace_poc._WORKERS) covers only threads started through workspace_poc; AnyIO worker
        # threads and this executor are not tracked.
        worker.shutdown(wait=True)
    assert audit.out == 0 and wc.current_scope() is None


EXPECT = {w: {"name": SPEC[w]["party_name"], "outbox": SPEC[w]["outbox"], "owner": OWNER[w], "qty": SPEC[w]["qty"],
              "workspace": f"ws{w}"} for w in ("A", "B")}
CONCURRENCY_TARGETS = ["direct", "four", "single", "four_null"]


def _check(body, w):
    assert body["same"] is True and {k: body[k] for k in EXPECT[w]} == EXPECT[w], (w, body)


@pytest.mark.parametrize("pg", CONCURRENCY_TARGETS, indirect=True)
def test_i_g_one_dedicated_worker_thread_serves_both_workspaces_with_the_right_context(probe):
    """DETERMINISTIC worker reuse: every operation runs on the single thread of a max_workers=1 executor, so the same
    real thread serves A and B by construction (asserted, not assumed). Each operation gets its request's context
    through the production hand-off (bind_to_current_context) and the production middleware/get_store/SqlStore path;
    between operations the worker's own context holds no scope, and no connection is checked out."""
    worker_thread = probe.worker.submit(threading.get_ident).result(10)
    served = {}
    order = ["A", "B", "A", "A", "B", "B", "A", "B"]
    for i, w in enumerate(order):
        assert probe.worker.submit(wc.current_scope).result(10) is None  # nothing left over from the last operation
        if i == 3:  # a refused request in between never reaches the worker and changes nothing for the next one
            r = probe.client.get("/probe/worker", headers={"Authorization": "Bearer nope"})
            assert r.status_code == 403
        r = probe.client.get("/probe/worker", headers=HDR[w])
        assert r.status_code == 200, (w, r.status_code)
        body = r.json()
        _check(body, w)  # right workspace, right store, identical id enq_1 read from the right schema
        assert body["thread"] == worker_thread and body["between"] == 0
        assert probe.audit.out == 0 and wc.current_scope() is None  # nothing held after the request
        served.setdefault(body["thread"], []).append(w)
    assert served == {worker_thread: order}  # ONE real thread served both workspaces, in order
    assert probe.worker.submit(wc.current_scope).result(10) is None
    assert probe.audit.count("mutation") == 0


@pytest.mark.parametrize("pg", CONCURRENCY_TARGETS, indirect=True)
def test_i_g_sequential_http_requests_on_one_event_loop_stay_isolated_and_hold_no_connection(probe):
    """The general HTTP path (FastAPI's own threadpool for sync routes, run_in_threadpool for async ones) on one
    persistent event loop. Which AnyIO worker runs a request is AnyIO's scheduling choice, so reuse is NOT asserted
    here (it is asserted deterministically above); isolation and connection release are asserted for every request."""
    c = probe.client
    order = ["A", "B", "A", "A", "B", "B", "A", "B"]
    for w in order:
        for path in ("/probe/sync", "/probe/async"):
            r = c.get(path, headers=HDR[w])
            assert r.status_code == 200, (w, path)
            body = r.json()
            _check(body, w)
            assert body["between"] == 0 and probe.audit.out == 0 and wc.current_scope() is None
    assert probe.audit.count("mutation") == 0


@pytest.mark.parametrize("pg", CONCURRENCY_TARGETS, indirect=True)
def test_i_g_overlapping_requests_across_and_within_workspaces_never_cross(probe):
    async def go():
        transport = httpx.ASGITransport(app=probe.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as cl:
            plan = [("A" if i % 3 else "B", "/probe/sync" if i % 2 else "/probe/async") for i in range(24)]
            got = await asyncio.wait_for(asyncio.gather(*(cl.get(p, headers=HDR[w]) for w, p in plan)), 120)
            return list(zip(plan, got))
    for (w, _p), r in asyncio.run(go()):
        assert r.status_code == 200
        _check(r.json(), w)
    assert probe.audit.out == 0 and probe.audit.peak >= 1 and probe.audit.count("mutation") == 0


@pytest.mark.parametrize("pg", ["direct", "four"], indirect=True)
def test_i_g_the_real_app_under_overlapping_requests_with_identical_ids(hosted):
    async def go():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as cl:
            plan = [("AB"[i % 2], ("/owner/outbox", "/runs/run_1/steps", "/settings", "/enquiries")[i % 4])
                    for i in range(24)]
            got = await asyncio.wait_for(asyncio.gather(*(cl.get(p, headers=HDR[w]) for w, p in plan)), 120)
            return list(zip(plan, got))
    for (w, path), r in asyncio.run(go()):
        assert r.status_code == 200, (w, path)
        body = r.json()
        if path == "/owner/outbox":
            assert body == SPEC[w]["outbox"]
        elif path == "/runs/run_1/steps":
            assert [s["summary"] for s in body] == SPEC[w]["steps"]
        elif path == "/settings":
            assert body["owner_phone"] == whatsapp.mask_phone(OWNER[w])
        else:
            assert next(e for e in body if e["id"] == "enq_1")["qty"] == SPEC[w]["qty"]


@pytest.mark.parametrize("pg", ["direct", "single"], indirect=True)
def test_i_g_sequences_after_failures_and_exceptions_stay_correct(probe):
    c = probe.client
    steps = [({"Authorization": "Bearer nope"}, 403, None), (HDR["A"], 200, "A"),
             ({"Authorization": "Bearer token-broken"}, 503, None), (HDR["B"], 200, "B"),
             ("boom-A", 500, None), (HDR["A"], 200, "A"), ("boom-B", 500, None), (HDR["B"], 200, "B"),
             ({}, 403, None), (HDR["A"], 200, "A")]
    for headers, status, w in steps:
        if isinstance(headers, str):
            r = c.get("/probe/boom", headers=HDR[headers[-1]])
            assert r.status_code == 500 and "route failure" not in r.text
            continue
        r = c.get("/probe/sync", headers=headers)
        assert r.status_code == status
        if w:
            _check(r.json(), w)
    assert probe.audit.out == 0 and wc.current_scope() is None


@pytest.mark.parametrize("pg", ["direct", "four"], indirect=True)
def test_i_g_background_tasks_detached_threads_and_bound_callables(probe):
    assert probe.client.get("/probe/background", headers=HDR["B"]).json() == {"ok": True}
    assert probe.later.pop(0) == ("background", SPEC["B"]["outbox"][0])  # ran inside the request's scope
    assert probe.client.get("/probe/detached", headers=HDR["A"]).json() == {"plain_thread": ["missing"]}
    (_, bound), = probe.later
    with pytest.raises(wc.WorkspaceContextClosed):
        bound()  # a continuation after the request ended has no authority, even with a copied context
    assert probe.audit.out == 0


@pytest.mark.parametrize("pg", ["direct", "four"], indirect=True)
def test_i_g_cancellation_after_a_real_read_resets_the_context_and_returns_the_connection(pg, monkeypatch):
    pair = _pair(pg)
    _hosted_env(monkeypatch)
    runtime = wc.HostedRuntime(membership=TokenMembership(TOKENS), directory=DictDirectory(_records(pair)),
                               stores=wc.SqlStoreResolver(pg.runtime))
    seen, outcome = [], {}

    async def inner(scope, receive, send):
        seen.append((wc.current_scope(), await run_in_threadpool(lambda: deps.get_store().owner_messages())))
        await asyncio.Event().wait()  # never set: only cancellation ends it

    holder = SimpleNamespace(state=SimpleNamespace())
    mw = wc.WorkspaceContextMiddleware(inner, routes=PROBE_ROUTES)

    async def run():
        wc.activate_hosted(holder, runtime)
        scope = {"type": "http", "method": "GET", "path": "/probe/sync", "app": holder,
                 "headers": [(b"authorization", b"Bearer token-a")]}
        task = asyncio.create_task(mw(scope, None, None))
        for _ in range(600):
            if seen:
                break
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        outcome["after"] = wc.current_scope()
    with Audit(pg.runtime) as audit:
        try:
            asyncio.run(run())
        finally:
            runtime.close()
    (scope_obj, outbox), = seen
    assert outbox == SPEC["A"]["outbox"] and scope_obj.active is False and outcome["after"] is None
    assert audit.out == 0


def test_i_g_shared_engine_lifecycle_through_the_hosted_lifespan(direct_env, monkeypatch):
    """A fresh SharedEngines (production) owned by HostedRuntime.build through hosted_lifespan on an isolated app:
    requests run on its runtime engine; at shutdown both engines are disposed exactly once; the admin engine is never
    reachable from the request path. The environment's own engines are untouched."""
    pg_ = SimpleNamespace(env=direct_env, kind="direct", runtime=direct_env.runtimes["main"], engine=direct_env.probe,
                          admin=direct_env.admin, tracker=direct_env.tracker, role=direct_env.role)
    pair = _pair(pg_)
    _hosted_env(monkeypatch)
    runtime_e = direct_env.new_runtime_engine(pool_size=1, max_overflow=0, pool_timeout=20)
    admin_e = wsg.make_admin_engine(direct_env.admin.url, pool_size=1, max_overflow=0,
                                    connect_timeout=poc.CONNECT_TIMEOUT_S)
    disposed = []
    for name, e in (("runtime", runtime_e), ("admin", admin_e)):
        event.listen(e, "engine_disposed", lambda _e, n=name: disposed.append(n))
    engines = wsg.SharedEngines(runtime_e, admin_e)
    later: list = []
    with Audit(runtime_e) as audit:
        app = _probe_app(audit, later)

        async def go():
            async with wc.hosted_lifespan(app, lambda: wc.HostedRuntime.build(
                    lambda: engines, membership=TokenMembership(TOKENS),
                    directory=DictDirectory(_records(pair)))) as rt:
                assert all(v is not admin_e for v in vars(rt._stores).values())
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as cl:
                    return [await cl.get("/probe/sync", headers=HDR[w]) for w in "ABAB"]
        try:
            got = asyncio.run(go())
        finally:
            engines.close()  # idempotent: a no-op when the lifespan already closed them
    for w, r in zip("ABAB", got):
        _check(r.json(), w)
    assert disposed == ["runtime", "admin"] and audit.out == 0 and wc.active_runtime(app) is None
    assert direct_env.runtimes["main"].pool.checkedout() == 0  # the environment's engine was only borrowed elsewhere


# ================================================================ H: driver, statements, backends; LAST
_IDLE_IN_TX = text("SELECT count(*) FROM pg_stat_activity WHERE datname = :d AND pid <> pg_backend_pid() "
                   "AND state LIKE 'idle in transaction%'")


def test_i_zz_direct_runtime_audit_after_the_module(direct_env):
    assert direct_env.ddl.count > 0 and direct_env.ddl.violations == []  # no DDL from any request path
    assert direct_env.driver_audit.checked > 0 and direct_env.driver_audit.violations == []  # no prepare, no autocommit
    rec = poc.StatementRecorder()
    rt = direct_env.runtimes["main"]
    rec.attach(rt)
    try:  # one more resolution + read, observed for session-level statements
        pair = _PAIRS.get(id(direct_env))
        if pair is not None:
            s = wc.SqlStoreResolver(rt).store_for(wc.WorkspaceRecord("wsA", pair.A, wc.WorkspaceConfig()))
            assert s.owner_messages() == SPEC["A"]["outbox"]
    finally:
        event.remove(rt, "before_cursor_execute", rec._on_execute)
    assert rec.violations == []
    assert rt.pool.checkedout() == 0
    with direct_env.probe.connect() as c:
        assert c.execute(_IDLE_IN_TX, {"d": poc.ALLOWED_DATABASE}).scalar() == 0
    assert not poc.live_workers()


def test_i_zz_pooled_audit_and_backend_hygiene_after_the_module(pooled_env):
    from api.tests.test_workspace_storage_pg import SWEEPS
    assert pooled_env.hygiene_before == {alias: [] for alias in SWEEPS}, pooled_env.hygiene_before
    assert pooled_env.ddl.violations == []
    assert pooled_env.recorder.count > 0 and pooled_env.recorder.violations == []
    assert pooled_env.driver_audit.checked > 0 and pooled_env.driver_audit.violations == []
    for name, e in pooled_env.runtimes.items():
        assert getattr(e.pool, "checkedout", lambda: 0)() == 0, name
    for alias, e in pooled_env.sweep_engines.items():
        rows = poc.backend_hygiene_sweep(e, poc.ALIAS_POOL_SIZE[alias])
        assert poc.hygiene_problems(rows, expected_search_path=pooled_env.expected_search_path,
                                    expected_backends=poc.ALIAS_POOL_SIZE[alias]) == [], alias
    with pooled_env.probe.connect() as c:
        assert c.execute(_IDLE_IN_TX, {"d": poc.ALLOWED_DATABASE}).scalar() == 0
    assert not poc.live_workers()
