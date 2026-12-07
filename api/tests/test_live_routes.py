"""T2.4 live routes for the dashboard. OWNER: Tarang. Run: pytest -q api/tests/test_live_routes.py

Checks the routes Priyanshu's dashboard reads against the shapes in web/mock/*.json and web/src/lib/types.ts:
names, JSON types and behaviour. GET /rates is enriched with party_name, landed_per_kg, reliability and stale,
computed from the store and engine.landed (never from mock values).

Every test gets its own seeded store (api.main.get_store and api.deps.get_store are patched), a pinned "today" and
scoped env (monkeypatch). Nothing is written to os.environ at import time.
"""
import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api.deps
import api.main
from engine.landed import landed_per_kg
from engine.money import r2
from shared.models import ApprovalRequest, Basis, FreightRate, Missing, Rate, StepType
import os as _os  # noqa: E402
from agent.templates import render as _render  # noqa: E402

# T3.4: a rate request exactly as request_rates renders it (approval-time checks refuse anything else)
RATE_REQUEST = _render("request_rates_no_qty", party_name="Sharma Steel", material="MS angle",
                       unit_name=_os.environ["UNIT_NAME"])

MOCK = Path(__file__).resolve().parents[2] / "web" / "mock"
TODAY = date(2026, 12, 5)  # pinned: stale flags must not change after the hackathon
OWNER = "910000000099"  # fake demo number
SUPPLIER_PHONE = "910000000001"  # seed: Sharma Steel

c = TestClient(api.main.app)


def mock(name: str):
    return json.loads((MOCK / name).read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("USE_FAKE_LLM", "1")
    monkeypatch.setenv("WHATSAPP_DRY_RUN", "1")
    monkeypatch.setenv("STT_PROVIDER", "fake")
    monkeypatch.setenv("OWNER_PHONE", OWNER)


@pytest.fixture
def store(monkeypatch):
    s = api.deps._seeded_store()
    monkeypatch.setattr(api.deps, "get_store", lambda: s)
    monkeypatch.setattr(api.main, "get_store", lambda: s)
    monkeypatch.setattr(api.main, "_today", lambda: TODAY, raising=False)
    return s


def add_rate(store, party_id="s_sharma", rate="84.20", basis=Basis.delivered, valid_until=date(2026, 12, 12),
             confirmed=True, material="MS angle", **kw) -> Rate:
    r = Rate(party_id=party_id, material=material, rate_per_kg_ex_gst=Decimal(rate), basis=basis,
             quoted_on=date(2026, 12, 1), valid_until=valid_until, confirmed_by_owner=confirmed, **kw)
    store.add_rate(r)
    return r


def rates(material="MS angle", include_unconfirmed=None) -> list[dict]:
    params = {"material": material}
    if include_unconfirmed is not None:
        params["include_unconfirmed"] = str(include_unconfirmed).lower()
    r = c.get("/rates", params=params)
    assert r.status_code == 200
    return r.json()


def row(rate_id: str, **kw) -> dict:
    return next(x for x in rates(**kw) if x["id"] == rate_id)


def engine_landed(r: Rate):
    res = landed_per_kg(r, None)
    return None if isinstance(res, Missing) else str(r2(res[0]))


def is_money(v) -> bool:
    if not isinstance(v, str):
        return False
    Decimal(v)  # raises if it is not a number
    return True


# ================================================================ GET /rates: shape and types
def test_rate_rows_have_every_mock_field_and_every_stored_field(store):
    mock_keys = set(mock("rates.json")[0])
    stored_keys = set(Rate.model_fields)
    for x in rates():
        assert mock_keys <= set(x), mock_keys - set(x)
        assert stored_keys <= set(x), stored_keys - set(x)


def test_rate_row_json_types_match_the_mock_contract(store):
    rel = add_rate(store, party_id="s_jindal")
    store.parties["s_jindal"].reliability = Decimal("88")
    for x in rates():
        assert isinstance(x["id"], str) and isinstance(x["party_id"], str)
        assert x["party_name"] is None or isinstance(x["party_name"], str)
        assert isinstance(x["material"], str)
        assert is_money(x["rate_per_kg_ex_gst"])
        assert x["basis"] in ("delivered", "ex_works")
        assert x["landed_per_kg"] is None or is_money(x["landed_per_kg"])
        assert date.fromisoformat(x["valid_until"])
        assert isinstance(x["confirmed_by_owner"], bool)
        assert x["reliability"] is None or is_money(x["reliability"])
        assert isinstance(x["stale"], bool)
    # mock: "reliability": "96" (a string, like every Decimal in the API), null = new / no data
    assert isinstance(mock("rates.json")[0]["reliability"], str)
    assert row(rel.id)["reliability"] == "88"


# ================================================================ party_name
def test_party_name_from_the_party_record(store):
    r = add_rate(store, party_id="s_gupta")
    assert row(r.id)["party_name"] == "Gupta Metals"


def test_missing_party_gives_null_name_and_reliability_but_keeps_the_rate(store):
    r = add_rate(store, party_id="s_ghost", rate="81.00")
    x = row(r.id)
    assert x["party_name"] is None and x["reliability"] is None
    assert x["landed_per_kg"] == "81.00"  # the rate itself is still known


# ================================================================ landed_per_kg (engine.landed, never guessed)
def test_delivered_landed_equals_the_engine(store):
    r = add_rate(store, rate="84.20", loading_per_kg=Decimal("0.35"))
    assert row(r.id)["landed_per_kg"] == engine_landed(r) == "84.55"


def test_ex_works_without_freight_is_null_never_free(store):
    r = add_rate(store, party_id="s_far", rate="80.00", basis=Basis.ex_works)
    assert engine_landed(r) is None
    assert row(r.id)["landed_per_kg"] is None


def test_ex_works_with_explicit_zero_freight_is_a_number_not_null(store):
    r = add_rate(store, party_id="s_far", rate="80.00", basis=Basis.ex_works, freight_per_kg=Decimal("0"))
    assert row(r.id)["landed_per_kg"] == engine_landed(r) == "80.00"


def test_ex_works_with_freight_on_the_rate(store):
    r = add_rate(store, party_id="s_far", rate="80.00", basis=Basis.ex_works, freight_per_kg=Decimal("4.5"),
                 loading_per_kg=Decimal("0.25"))
    assert row(r.id)["landed_per_kg"] == engine_landed(r) == "84.75"


def test_non_claimable_gst_without_percent_is_null(store):
    r = add_rate(store, rate="80.00", gst_claimable=False, gst_pct=None)
    assert row(r.id)["landed_per_kg"] is None


def test_non_claimable_gst_with_percent_is_included(store):
    r = add_rate(store, rate="80.00", gst_claimable=False, gst_pct=Decimal("18"))
    assert row(r.id)["landed_per_kg"] == engine_landed(r) == "94.40"


# ================================================================ reliability (passed through, never invented)
def test_unknown_reliability_stays_null(store):
    assert store.parties["s_sharma"].reliability is None
    r = add_rate(store, party_id="s_sharma")
    assert row(r.id)["reliability"] is None


@pytest.mark.parametrize("stored,shown", [(Decimal("88"), "88"), (Decimal("72.50"), "72.50"), (Decimal("0"), "0")])
def test_known_reliability_is_passed_through_as_a_string(store, stored, shown):
    store.parties["s_jindal"].reliability = stored
    r = add_rate(store, party_id="s_jindal")
    assert row(r.id)["reliability"] == shown  # "0" is a real score, not "no data"


# ================================================================ stale (valid_until < today)
@pytest.mark.parametrize("valid_until,stale", [
    (date(2026, 12, 4), True),   # expired yesterday
    (date(2026, 12, 5), False),  # valid until today: still fresh
    (date(2026, 12, 6), False),
])
def test_stale_boundary(store, valid_until, stale):
    r = add_rate(store, valid_until=valid_until)
    assert row(r.id)["stale"] is stale


def test_pending_and_stale_rates_keep_their_status(store):
    pending = add_rate(store, party_id="s_new", confirmed=False)
    pending_stale = add_rate(store, party_id="s_new", confirmed=False, valid_until=date(2026, 11, 30))
    confirmed_stale = add_rate(store, party_id="s_gupta", valid_until=date(2026, 11, 30))
    p, ps, cs = row(pending.id), row(pending_stale.id), row(confirmed_stale.id)
    assert p["confirmed_by_owner"] is False and p["stale"] is False
    assert ps["confirmed_by_owner"] is False and ps["stale"] is True
    assert cs["confirmed_by_owner"] is True and cs["stale"] is True


def test_seed_rate_book_numbers_come_from_the_engine(store):
    stored = {r.party_id: r for r in store.rates_for("MS angle", include_unconfirmed=True)}
    by_party = {x["party_id"]: x for x in rates()}
    for pid, r in stored.items():
        assert by_party[pid]["landed_per_kg"] == engine_landed(r)
    # the seed's ex-works quotes carry their own freight_per_kg (5.00, 3.10), so the engine can land them
    assert stored["s_far"].freight_per_kg == Decimal("5.00") and by_party["s_far"]["landed_per_kg"] == "85.00"
    assert stored["s_jindal"].freight_per_kg == Decimal("3.10") and by_party["s_jindal"]["landed_per_kg"] == "85.60"
    assert by_party["s_sharma"]["landed_per_kg"] == "84.20" and by_party["s_sharma"]["stale"] is False
    assert by_party["s_gupta"]["stale"] is True  # valid until 27 Nov
    assert by_party["s_jindal"]["stale"] is False  # valid until 9 Dec, today pinned to 5 Dec
    assert all(x["reliability"] is None for x in by_party.values())  # seed has no reliability yet


# ================================================================ filters and records preserved
def test_include_unconfirmed_filter_and_default(store):
    pending = add_rate(store, party_id="s_new", confirmed=False)
    assert pending.id in {x["id"] for x in rates()}  # route default: include_unconfirmed=true
    assert pending.id in {x["id"] for x in rates(include_unconfirmed=True)}
    assert pending.id not in {x["id"] for x in rates(include_unconfirmed=False)}


def test_material_filter_is_kept(store):
    sheet = add_rate(store, material="HR sheet", rate="70.00")
    assert sheet.id not in {x["id"] for x in rates()}
    assert [x["id"] for x in rates(material="hr sheet")] == [sheet.id]


def test_every_rate_record_is_listed_including_older_quotes(store):
    old = add_rate(store, party_id="s_sharma", rate="83.00")
    new = add_rate(store, party_id="s_sharma", rate="84.90")
    ids = [x["id"] for x in rates()]
    assert old.id in ids and new.id in ids
    assert len(ids) == len(store.rates_for("MS angle", include_unconfirmed=True))


def test_original_rate_fields_are_unchanged(store):
    r = add_rate(store, rate="84.20", gst_pct=Decimal("18"), is_firm=True)
    x = row(r.id)
    original = r.model_dump(mode="json")
    assert {k: x[k] for k in original} == original


# ================================================================ POST /rates/{id}/confirm
def test_confirm_rate_then_listed_as_confirmed(store):
    r = add_rate(store, party_id="s_new", confirmed=False)
    res = c.post(f"/rates/{r.id}/confirm")
    assert res.status_code == 200 and res.json() == {"ok": True}
    assert row(r.id)["confirmed_by_owner"] is True


def test_confirm_freight_rate_and_unknown_id(store):
    f = FreightRate(party_id="t_c", route_from="Mandi", route_to="Unit", trip_rate=Decimal("1600"),
                    capacity_kg=Decimal("1000"), quoted_on=date(2026, 12, 1), valid_until=date(2026, 12, 31))
    store.add_rate(f)
    assert c.post(f"/rates/{f.id}/confirm").json() == {"ok": True} and f.confirmed_by_owner
    assert c.post("/rates/rate_does_not_exist/confirm").status_code == 404


# ================================================================ GET /parties
def test_parties_never_include_phone_and_have_frontend_types(store):
    res = c.get("/parties")
    assert res.status_code == 200
    ps = res.json()
    assert len(ps) == len(store.parties)
    for p in ps:
        assert "phone" not in p
        assert isinstance(p["id"], str) and isinstance(p["name"], str)
        assert p["type"] in ("supplier", "transporter", "buyer", "owner")
        assert isinstance(p["is_new"], bool)
        assert p["reliability"] is None or is_money(p["reliability"])
        assert p["distance_km"] is None or is_money(p["distance_km"])
    assert SUPPLIER_PHONE not in res.text


# ================================================================ /runs and /runs/{id}/steps
def _simulate(text="MS angle 84 kilo GST alag delivered") -> str:
    res = c.post("/simulate/message", json={"from_phone": SUPPLIER_PHONE, "text": text})
    assert res.status_code == 200
    return res.json()["run_id"]


def test_runs_newest_first_with_frontend_types(store):
    first, second = _simulate("one"), _simulate("two")
    runs = c.get("/runs").json()
    assert {first, second} <= {r["id"] for r in runs}
    started = [datetime.fromisoformat(r["started_at"]) for r in runs]
    assert started == sorted(started, reverse=True)
    statuses = {"running", "done", "waiting_approval", "blocked", "error", "budget_exceeded"}
    for r in runs:
        assert isinstance(r["id"], str) and isinstance(r["event_id"], str) and r["status"] in statuses
        assert all(isinstance(r[k], int) for k in ("steps", "input_tokens", "output_tokens"))
        assert r["ended_at"] is None or datetime.fromisoformat(r["ended_at"])
        assert r["final_text"] is None or isinstance(r["final_text"], str)


def test_run_steps_match_the_mock_shape(store):
    run_id = _simulate()
    steps = c.get(f"/runs/{run_id}/steps").json()
    assert steps and set(mock("run_steps.json")[0]) <= set(steps[0])
    assert [s["idx"] for s in steps] == list(range(len(steps)))
    for s in steps:
        assert s["run_id"] == run_id and s["type"] in {t.value for t in StepType}
        assert s["name"] is None or isinstance(s["name"], str)
        assert isinstance(s["summary"], str) and isinstance(s["payload"], dict)
        assert datetime.fromisoformat(s["at"])


def test_unknown_run_has_no_steps(store):
    res = c.get("/runs/run_missing/steps")
    assert res.status_code == 200 and res.json() == []


# ================================================================ GET /owner/outbox
def test_owner_outbox_is_the_last_50_strings_in_order(store):
    for i in range(60):
        store.outbox_owner(f"message {i}", "run_x")
    out = c.get("/owner/outbox").json()
    assert out == [f"message {i}" for i in range(10, 60)]


# ================================================================ approvals
def _approval(store, preview=None) -> str:
    a = ApprovalRequest(id=store.new_id("appr"), run_id="run_x", action="request_rates",
                        args={"material": "MS angle", "qty_hint": None}, preview_text=preview or RATE_REQUEST,
                        to_party_id="s_sharma",
                        created_at=datetime(2026, 12, 5, 10, 0))
    return store.add_approval(a)


def test_pending_approvals_match_the_mock_shape(store):
    aid = _approval(store)
    res = c.get("/approvals", params={"status": "pending"})
    assert res.status_code == 200
    (a,) = res.json()
    assert set(mock("approvals.json")[0]) <= set(a)
    assert a["id"] == aid and a["status"] == "pending" and isinstance(a["args"], dict)
    assert a["action"] in ("send_quote", "send_message", "request_rates", "award_order")
    assert isinstance(a["preview_text"], str) and datetime.fromisoformat(a["created_at"])
    assert c.get("/approvals", params={"status": "approved"}).json() == []
    assert c.get("/approvals").json() == res.json()  # default status=pending


def test_approve_then_double_approve_is_409(store):
    aid = _approval(store)
    res = c.post(f"/approvals/{aid}/decide", json={"approved": True, "note": "ok"})
    assert res.status_code == 200 and res.json() == {"ok": True, "status": "approved", "sent": {"dry_run": True}}
    assert c.get("/approvals").json() == []
    (a,) = c.get("/approvals", params={"status": "approved"}).json()
    assert a["decided_by"] == "owner_dashboard" and a["owner_note"] == "ok" and datetime.fromisoformat(a["decided_at"])
    assert c.post(f"/approvals/{aid}/decide", json={"approved": True}).status_code == 409


def test_reject_sends_nothing(store):
    aid = _approval(store)
    res = c.post(f"/approvals/{aid}/decide", json={"approved": False})
    assert res.json() == {"ok": True, "status": "rejected", "sent": None}


def test_unknown_approval_is_409(store):
    assert c.post("/approvals/appr_missing/decide", json={"approved": True}).status_code == 409


def test_leak_is_blocked_before_sending(store):
    aid = _approval(store, preview="Our margin is fine, rate 84")
    res = c.post(f"/approvals/{aid}/decide", json={"approved": True})
    assert res.status_code == 422 and "G7" in res.json()["detail"]
    assert store.approvals[aid].status.value == "rejected"
