"""T3.1 store activation: DATABASE_URL picks the store, the app starts and stops it, nothing falls back to memory.
OWNER: Tarang. Offline: temporary SQLite files only, FakeLLM, fake STT, WhatsApp dry run, network blocked.
PostgreSQL is checked without a server (the driver's connect is replaced and never reaches the network).
"""
from __future__ import annotations

import os
import threading
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import CheckConstraint, MetaData, create_engine, func, select, text

import api.deps
import api.main
import api.store_sql as sq
from agent.llm import FakeLLM
from agent.store import InMemoryStore
from api import whatsapp
from api.store_sql import SqlStore
from shared.models import ApprovalRequest, ApprovalStatus, Basis, Rate

OWNER = "910000000099"  # fake demo numbers
SUPPLIER = "910000000001"
SECRET = "s3cret-not-real"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k, v in {"WHATSAPP_DRY_RUN": "1", "USE_FAKE_LLM": "1", "STT_PROVIDER": "fake", "OWNER_PHONE": OWNER,
                 "WHATSAPP_APP_SECRET": ""}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    def no_network(self, request):
        raise AssertionError(f"real network call attempted to {request.url.host}")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    api.deps.close_store()  # every test starts with no store chosen yet
    whatsapp._clear_transport_log()
    yield
    api.deps.close_store()  # and leaves none open (releases SQLite files before tmp_path cleanup)
    whatsapp._clear_transport_log()


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "udyogsaathi.db"
    url = f"sqlite:///{path.as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    return path, url


def _count(store, table):
    with store.engine.connect() as c:
        return c.execute(select(func.count()).select_from(sq.metadata.tables[table])).scalar_one()


SEEDED = {"parties": 9, "rates": 4, "freight_rates": 2, "recipes": 1, "settings": 1}


def _seed_counts(store):
    return {t: _count(store, t) for t in SEEDED}


# ================================================================ selection
def test_unset_database_url_keeps_the_seeded_inmemory_store():
    s = api.deps.get_store()
    assert type(s) is InMemoryStore and s.settings().owner_phone == OWNER
    assert len(s.rates_for("MS angle")) == 4


def test_empty_or_blank_database_url_keeps_the_inmemory_store(monkeypatch):
    for value in ("", "   "):
        monkeypatch.setenv("DATABASE_URL", value)
        api.deps.close_store()
        assert type(api.deps.get_store()) is InMemoryStore


def test_a_sqlite_url_selects_a_seeded_sqlstore_with_the_configured_owner(db):
    path, url = db
    s = api.deps.get_store()
    assert isinstance(s, SqlStore) and path.exists()
    assert s.settings().owner_phone == OWNER  # from OWNER_PHONE, never from stored data
    assert _seed_counts(s) == SEEDED
    assert [r.id for r in s.rates_for("MS angle")] == ["rate_1", "rate_2", "rate_3", "rate_4"]


def test_repeated_calls_share_one_store_and_one_engine(db):
    s = api.deps.get_store()
    assert all(api.deps.get_store() is s for _ in range(5))
    rec = api.deps.RunRecordingStore(api.deps.get_store())
    assert rec._store is s


def test_concurrent_first_access_creates_one_store_and_seeds_once(db, monkeypatch):
    made = []
    real = SqlStore

    def counting(*a, **kw):
        s = real(*a, **kw)
        made.append(s)
        return s
    monkeypatch.setattr(sq, "SqlStore", counting)
    barrier, got = threading.Barrier(8), []

    def go():
        barrier.wait()
        got.append(api.deps.get_store())
    threads = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(made) == 1 and len(got) == 8 and all(g is made[0] for g in got)
    assert _seed_counts(made[0]) == SEEDED


# ================================================================ failures: explicit, no memory fallback
def test_an_unknown_database_url_fails_and_never_falls_back(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"notadb://user:{SECRET}@host/db")
    for _ in range(2):  # the failure is not cached as a store either
        with pytest.raises(api.deps.StoreInitError) as err:
            api.deps.get_store()
        assert SECRET not in str(err.value) and SECRET not in repr(err.value.__cause__)
    assert api.deps._store is None


def test_an_unparseable_database_url_fails_without_echoing_it(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"this is not a url {SECRET}")
    with pytest.raises(api.deps.StoreInitError) as err:
        api.deps.get_store()
    assert SECRET not in str(err.value) and api.deps._store is None


def test_a_database_that_cannot_be_reached_fails_without_showing_the_password(monkeypatch):
    import psycopg
    monkeypatch.setenv("DATABASE_URL", f"postgresql://app_user:{SECRET}@db.example.invalid:6543/postgres")

    def refuse(*a, **kw):
        raise psycopg.OperationalError(f"connection refused (password {kw.get('password')})")
    monkeypatch.setattr(psycopg, "connect", refuse)
    with pytest.raises(api.deps.StoreInitError) as err:
        api.deps.get_store()
    assert SECRET not in str(err.value) and "OperationalError" in str(err.value)
    assert err.value.__cause__ is None or SECRET not in str(err.value.__cause__)
    assert api.deps._store is None


def test_a_failed_seed_leaves_no_store_behind_and_releases_the_file(db, monkeypatch):
    path, _ = db
    made = []
    real = SqlStore

    def counting(*a, **kw):
        s = real(*a, **kw)
        made.append(s)
        return s
    monkeypatch.setattr(sq, "SqlStore", counting)
    original_seed = real.seed

    def boom(self, *a, **k):
        raise RuntimeError("seed file unreadable")
    monkeypatch.setattr(real, "seed", boom)
    with pytest.raises(api.deps.StoreInitError):
        api.deps.get_store()
    assert api.deps._store is None and made[0].engine.pool.checkedout() == 0
    os.replace(path, path.with_suffix(".moved"))  # the failed store let go of the file (Windows would refuse)
    os.replace(path.with_suffix(".moved"), path)
    monkeypatch.setattr(real, "seed", original_seed)
    s = api.deps.get_store()  # a later start works; the failed seed left nothing half-done
    assert len(made) == 2 and _seed_counts(s) == SEEDED


def test_an_older_schema_is_reported_and_left_untouched(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    eng = create_engine(f"sqlite:///{path.as_posix()}")
    with eng.begin() as c:  # an obsolete layout: a rates table without most columns
        c.execute(text("CREATE TABLE rates (seq INTEGER PRIMARY KEY, id TEXT, rate TEXT)"))
        c.execute(text("INSERT INTO rates (id, rate) VALUES ('rate_1', '84.20')"))
    eng.dispose()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path.as_posix()}")
    with pytest.raises(api.deps.StoreInitError) as err:
        api.deps.get_store()
    assert "rates" in str(err.value) and "schema" in str(err.value).lower()
    assert api.deps._store is None
    os.replace(path, path.with_suffix(".moved"))  # the refused store let go of the file (Windows would refuse)
    os.replace(path.with_suffix(".moved"), path)
    eng = create_engine(f"sqlite:///{path.as_posix()}")
    with eng.connect() as c:  # nothing was reset, recreated or added
        assert c.execute(text("SELECT id, rate FROM rates")).all() == [("rate_1", "84.20")]
        tables = {r[0] for r in c.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))}
    eng.dispose()
    assert tables == {"rates"}


def test_a_database_without_the_rate_checks_is_reported(tmp_path, monkeypatch):
    path = tmp_path / "phase_a.db"
    old = MetaData()
    for t in sq.metadata.tables.values():
        copy = t.to_metadata(old)
        for ck in [ck for ck in copy.constraints if isinstance(ck, CheckConstraint)]:
            copy.constraints.discard(ck)
    eng = create_engine(f"sqlite:///{path.as_posix()}")
    old.create_all(eng)
    eng.dispose()
    with pytest.raises(sq.SchemaMismatchError) as err:
        SqlStore(f"sqlite:///{path.as_posix()}")
    assert "ck_rates_one_decision" in str(err.value) and "ck_freight_rates_one_decision" in str(err.value)


def test_a_current_schema_opens_normally(tmp_path):
    url = f"sqlite:///{(tmp_path / 'ok.db').as_posix()}"
    SqlStore(url).close()
    s = SqlStore(url)  # second open: same schema, no error
    s.close()


# ================================================================ application lifecycle
def test_startup_initialises_and_seeds_before_serving_and_shutdown_releases_the_file(db):
    path, _ = db
    with TestClient(api.main.app) as c:
        s = api.deps._store
        assert isinstance(s, SqlStore) and _seed_counts(s) == SEEDED  # ready before the first request
        assert c.get("/health").json()["ok"] is True
    assert api.deps._store is None and s.engine.pool.checkedout() == 0
    for f in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        if f.exists():
            os.remove(f)  # Windows refuses this while any connection is still open


def test_a_failing_database_stops_startup(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "notadb://nowhere")
    with pytest.raises(api.deps.StoreInitError):
        with TestClient(api.main.app):
            pass  # never reached: the app does not start, so /health never says ok
    assert api.deps._store is None


def test_restarts_keep_every_record_and_never_reseed(db, monkeypatch):
    """Start the real app on a SQLite file, work through the API and the WhatsApp simulation, stop it, start it
    again on the same file: runs, messages, transcripts, settings and decisions are all still there."""
    from agent.evals.fixtures import FAKE_TRANSCRIPTS
    monkeypatch.setattr(api.deps, "get_llm", lambda: FakeLLM(
        [{"tool": "notify_owner", "input": {"text": "Sharma Steel sent a rate."}}]))
    with TestClient(api.main.app) as c:
        s = api.deps.get_store()
        text_run = c.post("/simulate/message", json={"from_phone": SUPPLIER, "text": "MS angle 83.10 delivered"})
        voice = c.post("/simulate/message", json={"from_phone": SUPPLIER, "media_id": "demo_voice_sharma"})
        got = c.get("/settings").json()
        assert c.put("/settings", json={**got, "floor_pct": "0.17"}).status_code == 200
        wrong = s.add_rate(Rate(party_id="s_gupta", material="MS angle", rate_per_kg_ex_gst=D("10.00"),
                                gst_pct=D("18"), basis=Basis.delivered, quoted_on=date.today(),
                                valid_until=date.today() + timedelta(days=5)))
        assert c.post(f"/rates/{wrong}/reject").status_code == 200
        from agent.templates import render  # T3.4: a real fixed-template request (decision-time checks)
        aid = s.add_approval(ApprovalRequest(id=s.new_id("appr"), run_id="run_x", action="request_rates",
                                             args={"material": "MS angle", "qty_hint": None}, to_party_id="s_sharma",
                                             preview_text=render("request_rates_no_qty", party_name="Sharma Steel",
                                                                 material="MS angle",
                                                                 unit_name=os.environ["UNIT_NAME"]),
                                             created_at=datetime.now()))
        r = c.post(f"/approvals/{aid}/decide", json={"approved": True, "note": "ok"})
        assert r.status_code == 200 and r.json()["sent"] == {"dry_run": True}
        before = {"runs": c.get("/runs").json(), "outbox": c.get("/owner/outbox").json(),
                  "parties": c.get("/parties").json(), "counts": _seed_counts(s)}
    assert api.deps._store is None  # shut down, engine disposed

    with TestClient(api.main.app) as c:  # a restart on the same file
        s2 = api.deps.get_store()
        assert s2 is not s and isinstance(s2, SqlStore)
        assert c.get("/runs").json() == before["runs"] and len(before["runs"]) >= 4
        assert c.get("/owner/outbox").json() == before["outbox"] and "Sharma Steel sent a rate." in before["outbox"]
        assert c.get("/parties").json() == before["parties"]
        assert _seed_counts(s2) == before["counts"]  # seeding again changed nothing
        assert [r.id for r in s2.rates_for("MS angle")] == ["rate_1", "rate_2", "rate_3", "rate_4"]
        raw = s2.get_raw_input(text_run.json()["raw_input_id"])
        assert raw.text == "MS angle 83.10 delivered" and raw.party_id == "s_sharma"
        assert s2.get_raw_input(voice.json()["raw_input_id"]).text == FAKE_TRANSCRIPTS["demo_voice_sharma"]
        settings = c.get("/settings").json()
        assert settings["floor_pct"] == "0.17" and settings["owner_phone"] == whatsapp.mask_phone(OWNER)
        assert s2.get_rate(wrong).rejected_by_owner is True
        assert wrong not in [x["id"] for x in c.get("/rates").json()]
        assert c.post(f"/rates/{wrong}/confirm").status_code == 409
        (a,) = c.get("/approvals", params={"status": "approved"}).json()
        assert (a["id"], a["decided_by"], a["owner_note"]) == (aid, "owner_dashboard", "ok")
        assert c.post(f"/approvals/{aid}/decide", json={"approved": True}).status_code == 409
        assert int(s2.new_id("x").split("_")[1]) > int(aid.split("_")[1])  # ids continue, never repeat


# ================================================================ PostgreSQL readiness (offline)
def test_postgres_engine_uses_psycopg_pre_ping_and_no_prepared_statements(monkeypatch):
    import psycopg
    seen = {}

    def capture(*a, **kw):
        seen.update(kw)
        raise psycopg.OperationalError("offline test: no server")
    monkeypatch.setattr(psycopg, "connect", capture)
    for given in (f"postgres://app_user:{SECRET}@db.example.invalid:6543/postgres",
                  f"postgresql://app_user:{SECRET}@db.example.invalid:6543/postgres"):
        seen.clear()
        engine = sq._make_engine(given)
        assert engine.dialect.driver == "psycopg" and engine.pool._pre_ping is True
        assert SECRET not in str(engine.url) and SECRET not in repr(engine)
        with pytest.raises(Exception):
            engine.connect()
        assert "prepare_threshold" in seen and seen["prepare_threshold"] is None  # Supabase transaction pooler
        assert seen.get("host") == "db.example.invalid" and seen.get("port") in (6543, "6543")
        engine.dispose()


def test_sqlite_engine_is_unchanged():
    engine = sq._make_engine("sqlite:///:memory:")
    assert engine.dialect.name == "sqlite"
    engine.dispose()
