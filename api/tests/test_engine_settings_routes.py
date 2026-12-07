"""T3.3 + T3.5: enquiry routes on the real engine, settings validation and re-costing, stale-rate alerts.
OWNER: Tarang. Both stores: InMemoryStore and SqlStore on a temporary SQLite file. FakeLLM, WhatsApp dry run, no
network; numbers are checked against engine.cost_enquiry / engine.price_check called directly on the same data.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal as D

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

import api.deps
import api.main
from agent.llm import FakeLLM
from agent.store import InMemoryStore
from agent.tools.math_tools import find_recipe
from api import whatsapp
from engine import cost_enquiry, price_check
from shared.models import AgentEvent, Basis, EventKind, FreightRate, Rate, Settings

OWNER = "910000000099"  # fake demo number
DAY = date(2026, 12, 4)  # the seed's rates are costable on this day (Gupta's is already stale)
client = TestClient(api.main.app)
ENQ = {"buyer_id": "b_auto", "product": "steel bracket", "qty": 500, "place": "Pune", "freight_payer": "buyer",
       "buyer_price": "120"}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k, v in {"WHATSAPP_DRY_RUN": "1", "USE_FAKE_LLM": "1", "STT_PROVIDER": "fake", "OWNER_PHONE": OWNER}.items():
        monkeypatch.setenv(k, v)

    def no_network(self, request):
        raise AssertionError(f"real network call attempted to {request.url.host}")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    monkeypatch.setattr(api.main, "_today", lambda: DAY)
    monkeypatch.setattr(api.deps, "get_llm", lambda: FakeLLM([]))  # every agent run just ends
    whatsapp._clear_transport_log()
    yield
    whatsapp._clear_transport_log()


@pytest.fixture(params=["memory", "sql"])
def store(request, tmp_path, monkeypatch):
    if request.param == "memory":
        s = api.deps._seeded_store()
    else:
        from api.store_sql import SqlStore
        s = SqlStore(f"sqlite:///{(tmp_path / 't33.db').as_posix()}", owner_phone=OWNER)
        s.seed()
    monkeypatch.setattr(api.deps, "get_store", lambda: s)
    monkeypatch.setattr(api.main, "get_store", lambda: s)
    yield s
    if request.param == "sql":
        s.close()


def enquiry_count(s) -> int:
    if isinstance(s, InMemoryStore):
        return len(s.enquiries)
    from api.store_sql import enquiries
    with s._read() as c:
        return c.execute(select(func.count()).select_from(enquiries)).scalar_one()


def nothing_sent(s) -> bool:
    return whatsapp.transport_log() == [] and s.list_approvals() == []


def create(**over) -> str:
    r = client.post("/enquiries", json=ENQ | over)
    assert r.status_code == 200, r.text
    return r.json()["enquiry_id"]


def cost(s, eid: str, day: date = DAY) -> None:
    """Cost it the way the agent does: an enquiry_created run whose model calls cost_enquiry."""
    api.deps.get_llm = lambda: FakeLLM([{"tool": "cost_enquiry", "input": {"enquiry_id": eid}}])
    try:
        api.deps.process_event(AgentEvent(id=s.new_id("ev"), kind=EventKind.enquiry_created, enquiry_id=eid,
                                          created_at=datetime.combine(day, datetime.min.time())))
    finally:
        api.deps.get_llm = lambda: FakeLLM([])
    assert s.get_result(eid) is not None


def direct(s, eid: str, day: date = DAY):
    e = s.get_enquiry(eid)
    recipe = find_recipe(s, e.product)
    return cost_enquiry(e, s.rates_for(recipe.material), s.freight_rates(), recipe, s.settings(), day)


# ================================================================ POST /enquiries
def test_create_stores_one_enquiry_and_runs_the_agent_on_it(store, monkeypatch):
    seen = []
    real = api.deps.process_event
    monkeypatch.setattr(api.main, "process_event", lambda ev: seen.append(ev) or real(ev))
    # a model that tries to create a second enquiry is refused by the allowlist (G1)
    monkeypatch.setattr(api.deps, "get_llm", lambda: FakeLLM([{"tool": "create_enquiry", "input": {
        "product": "steel bracket", "qty": 500, "place": "Pune"}}]))
    r = client.post("/enquiries", json=ENQ)
    assert r.status_code == 200
    eid, run_id = r.json()["enquiry_id"], r.json()["run_id"]
    assert enquiry_count(store) == 1
    e = store.get_enquiry(eid)
    assert (e.buyer_id, e.product, e.qty, e.place, e.freight_payer, e.buyer_price) == \
        ("b_auto", "steel bracket", 500, "Pune", "buyer", D("120"))
    (ev,) = seen
    assert ev.kind == EventKind.enquiry_created and ev.enquiry_id == eid
    assert run_id in [run.id for run in store.list_runs()]
    assert any(st.type.value == "guardrail_block" and st.name == "G1" for st in store.steps_for(run_id))
    assert nothing_sent(store)


def test_a_buyer_and_a_buyer_price_may_be_left_out(store):
    eid = create(buyer_id=None, buyer_price=None)
    e = store.get_enquiry(eid)
    assert e.buyer_id is None and e.buyer_price is None


@pytest.mark.parametrize("bad", [
    {"product": None}, {"product": "   "}, {"qty": 0}, {"qty": -5}, {"place": ""}, {"freight_payer": "nobody"},
    {"buyer_price": "0"}, {"buyer_price": "NaN"}, {"buyer_price": "Infinity"},
    {"buyer_id": "b_nobody"}, {"buyer_id": "s_sharma"},  # unknown party; a supplier is not a buyer
])
def test_bad_enquiries_are_refused_and_nothing_is_stored(store, bad):
    r = client.post("/enquiries", json=ENQ | bad)
    assert r.status_code == 422
    assert enquiry_count(store) == 0 and store.list_runs() == []


@pytest.mark.parametrize("field", ["product", "place", "freight_payer", "qty"])
def test_nothing_is_defaulted_for_the_owner(store, field):
    r = client.post("/enquiries", json={k: v for k, v in ENQ.items() if k != field})
    assert r.status_code == 422 and field in r.text and enquiry_count(store) == 0


# ================================================================ GET /enquiries/{id}/result
def test_unknown_and_uncosted_enquiries_never_get_a_stand_in(store):
    r = client.get("/enquiries/enq_nope/result")
    assert r.status_code == 404 and "unknown enquiry" in r.json()["detail"]
    eid = create()  # the agent run ends without costing it
    r = client.get(f"/enquiries/{eid}/result")
    assert r.status_code == 409 and "not costed" in r.json()["detail"]
    assert "enq_demo" not in r.text


def test_the_result_is_the_stored_one_for_that_enquiry_and_equals_the_engine(store):
    first, second = create(), create(qty=1000, buyer_price=None)
    cost(store, first)
    cost(store, second)
    for eid in (first, second):
        api_res, want = client.get(f"/enquiries/{eid}/result").json(), direct(store, eid)
        assert api_res["enquiry_id"] == eid
        assert (D(api_res["expected_cost"]), D(api_res["worst_cost"]), D(api_res["walk_away"])) == \
            (want.expected_cost, want.worst_cost, want.walk_away)
        assert {p["name"]: D(p["price"]) for p in api_res["price_points"]} == \
            {p.name: p.price for p in want.price_points}
    first_res = client.get(f"/enquiries/{first}/result").json()
    assert D(first_res["expected_cost"]) == D("99.36")  # seed-only number, as in engine/tests/test_cost.py
    assert first_res["light_at_buyer_price"] == direct(store, first).light_at_buyer_price.value
    assert client.get(f"/enquiries/{second}/result").json()["light_at_buyer_price"] is None


# ================================================================ GET /enquiries/{id}/price
def test_price_check_equals_the_engine_and_is_read_only(store):
    eid = create()
    cost(store, eid)
    stored = store.get_result(eid)
    suggested = next(p.price for p in stored.price_points if p.name == "suggested")
    for p in ("90", "110", str(stored.walk_away), "120", str(suggested), "150.50"):
        got = client.get(f"/enquiries/{eid}/price", params={"p": p})
        assert got.status_code == 200
        want = price_check(stored, D(p), store.settings())
        body = got.json()
        assert (body["light"], D(body["profit_per_piece"]), D(body["margin_pct"]), D(body["price"])) == \
            (want.light.value, want.profit_per_piece, want.margin_pct, want.price)
    assert client.get(f"/enquiries/{eid}/price", params={"p": "90"}).json()["light"] == "red"  # below the floor
    assert nothing_sent(store)  # evaluating a red price drafted and sent nothing


@pytest.mark.parametrize("p", ["0", "-1", "NaN", "Infinity", "-Infinity", "abc", ""])
def test_invalid_prices_are_refused(store, p):
    eid = create()
    cost(store, eid)
    assert client.get(f"/enquiries/{eid}/price", params={"p": p}).status_code == 422


def test_price_check_on_missing_or_uncosted_enquiries_matches_the_result_route(store):
    assert client.get("/enquiries/enq_nope/price", params={"p": "120"}).status_code == 404
    eid = create()
    assert client.get(f"/enquiries/{eid}/price", params={"p": "120"}).status_code == 409


# ================================================================ PUT /settings
def test_a_partial_update_changes_only_what_was_sent(store):
    before = client.get("/settings").json()
    r = client.put("/settings", json={"floor_pct": "0.16"})
    assert r.status_code == 200
    assert r.json() == before | {"floor_pct": "0.16"}
    assert store.settings().floor_pct == D("0.16") and store.settings().target_pct == D(before["target_pct"])


def test_zero_floor_follows_the_engine_rule(store):
    assert client.put("/settings", json={"floor_pct": "0", "cushion_pct": "0"}).status_code == 200
    assert store.settings().floor_pct == 0 and store.settings().cushion_pct == 0


@pytest.mark.parametrize("body,says", [
    ({"floor_pct": "0.70"}, "floor_pct must be between 0 and 60%"),
    ({"floor_pct": "0.25"}, "target_pct (0.20) must be above floor_pct (0.25)"),  # valid alone, invalid together
    ({"stretch_pct": "0.20"}, "stretch_pct"),
    ({"cushion_pct": None}, "cushion_pct"),
    ({"buffer_volatile": "lots"}, "buffer_volatile"),
    ({"floor": "0.1"}, "unknown setting(s): floor"),
])
def test_invalid_settings_are_a_readable_422_and_change_nothing(store, body, says):
    before = store.settings()
    r = client.put("/settings", json=body)
    assert r.status_code == 422 and says in r.json()["detail"]
    assert store.settings() == before


def test_a_body_that_is_not_an_object_is_refused(store):
    before = store.settings()
    assert client.put("/settings", json=["floor_pct", "0.1"]).status_code == 422
    assert store.settings() == before


def test_the_owner_number_is_never_taken_or_shown(store):
    r = client.put("/settings", json={"owner_phone": "919999999999", "floor_pct": "0.16"})
    assert r.status_code == 200 and OWNER not in r.text and "919999999999" not in r.text
    assert store.settings().owner_phone == OWNER
    assert OWNER not in client.get("/settings").text


def test_costing_changed_lists_only_engine_settings():
    base = Settings()
    assert api.main.costing_changed(base, Settings(cost_of_money=D("0.12"))) == []
    assert api.main.costing_changed(base, Settings(floor_pct=D("0.150"))) == []  # same value, other spelling
    assert api.main.costing_changed(base, Settings(floor_pct=D("0.10"), draft_wastage=D("0.07"))) == \
        ["floor_pct", "draft_wastage"]
    assert api.main.costing_changed(base, Settings(price_move_threshold_pct=D("0.10"))) == []


# ================================================================ GET /enquiries
def test_enquiries_are_listed_newest_first_with_ties_later_stored_first(store):
    assert client.get("/enquiries").json() == []
    from shared.models import Enquiry
    t = lambda h: datetime(2026, 12, 4, h)  # noqa: E731
    for eid, at in (("enq_a", t(9)), ("enq_b", t(11)), ("enq_c", t(10)), ("enq_d", t(11))):
        store.add_enquiry(Enquiry(id=eid, buyer_id=None, product="steel bracket", qty=10, place="Pune",
                                  freight_payer="buyer", created_at=at))
    assert [e.id for e in store.list_enquiries()] == ["enq_d", "enq_b", "enq_c", "enq_a"]
    got = client.get("/enquiries").json()
    assert [e["id"] for e in got] == ["enq_d", "enq_b", "enq_c", "enq_a"] and got[0]["qty"] == 10


def test_posted_enquiries_are_listed(store):
    first, second = create(), create(qty=700)
    assert [e["id"] for e in client.get("/enquiries").json()][:2] == [second, first]


# ================================================================ re-costing on PUT /settings
LOWER = {"floor_pct": "0.05", "cushion_pct": "0", "target_pct": "0.10", "stretch_pct": "0.15"}


def test_a_costing_change_recosts_every_costed_enquiry_and_later_reads_follow_it(store):
    eid, other, uncosted = create(), create(qty=1000), create()
    cost(store, eid)
    cost(store, other)
    old = store.get_result(eid)
    assert client.put("/settings", json=LOWER).status_code == 200
    for e in (eid, other):
        new, want = store.get_result(e), direct(store, e)
        assert new.enquiry_id == e
        assert (new.walk_away, new.worst_cost, [p.price for p in new.price_points]) == \
            (want.walk_away, want.worst_cost, [p.price for p in want.price_points])
    assert store.get_result(eid).walk_away < old.walk_away and store.get_result(eid).worst_cost == old.worst_cost
    assert store.get_enquiry(eid).qty == 500 and store.get_result(uncosted) is None  # uncosted stays uncosted
    want = direct(store, eid)
    assert D(client.get(f"/enquiries/{eid}/result").json()["walk_away"]) == want.walk_away
    price = client.get(f"/enquiries/{eid}/price", params={"p": str(old.walk_away)}).json()
    assert price["light"] == price_check(want, old.walk_away, store.settings()).light.value
    assert nothing_sent(store) and enquiry_count(store) == 3


def test_a_failed_recost_changes_neither_settings_nor_results(store):
    good, bad = create(), create(product="widget")
    cost(store, good)
    store.save_result(store.get_result(good).model_copy(update={"enquiry_id": bad}))  # costed before, no recipe now
    before, results = store.settings(), (store.get_result(good), store.get_result(bad))
    r = client.put("/settings", json=LOWER)
    assert r.status_code == 422
    assert bad in r.json()["detail"] and "no recipe for widget" in r.json()["detail"]
    assert "Settings not changed" in r.json()["detail"]
    assert store.settings() == before and (store.get_result(good), store.get_result(bad)) == results
    assert nothing_sent(store)


def test_non_costing_changes_do_not_recost(store, monkeypatch):
    eid = create()
    cost(store, eid)
    monkeypatch.setattr(api.main, "recost_enquiries", lambda *a, **k: pytest.fail("must not re-cost"))
    r = client.put("/settings", json={"cost_of_money": "0.12", "price_move_threshold_pct": "0.08",
                                      "floor_pct": "0.150"})  # same floor, other spelling
    assert r.status_code == 200 and store.settings().cost_of_money == D("0.12")


def test_a_concurrent_settings_change_wins_and_this_one_is_a_409(store, monkeypatch):
    eid = create()
    cost(store, eid)
    kept = store.get_result(eid)
    real = api.main.recost_enquiries

    def meanwhile(*a, **k):
        out = real(*a, **k)
        store.save_settings(store.settings().model_copy(update={"floor_pct": D("0.12")}))  # another update lands
        return out
    monkeypatch.setattr(api.main, "recost_enquiries", meanwhile)
    r = client.put("/settings", json=LOWER)
    assert r.status_code == 409 and "Reload" in r.json()["detail"]
    assert store.settings().floor_pct == D("0.12") and store.settings().target_pct == D("0.20")
    assert store.get_result(eid) == kept  # results from the obsolete settings were not written


def test_settings_and_results_roll_back_together(store, monkeypatch):
    if isinstance(store, InMemoryStore):
        pytest.skip("InMemoryStore writes plain assignments under a lock; nothing can fail half-way")
    eid = create()
    cost(store, eid)
    before, kept = store.settings(), store.get_result(eid)

    def boom(c, settings):
        raise RuntimeError("disk full")
    monkeypatch.setattr(store, "_write_settings", boom)  # fails after the results were written
    with pytest.raises(RuntimeError):
        client.put("/settings", json=LOWER)
    monkeypatch.undo()
    assert store.settings() == before and store.get_result(eid) == kept


def test_compare_and_set_refuses_an_obsolete_expectation(store):
    eid = create()
    cost(store, eid)
    stale_view, kept = store.settings(), store.get_result(eid)
    store.save_settings(stale_view.model_copy(update={"cushion_pct": D("0.03")}))
    changed = kept.model_copy(update={"walk_away": D("1.00")})
    assert store.save_settings_and_results(stale_view, Settings(), [changed]) is False
    assert store.get_result(eid) == kept and store.settings().cushion_pct == D("0.03")


# ================================================================ price-move threshold setting
def test_the_threshold_is_a_fraction_with_a_5_percent_default(store):
    assert client.get("/settings").json()["price_move_threshold_pct"] == "0.05"
    assert client.put("/settings", json={"price_move_threshold_pct": "1"}).status_code == 200
    for bad in ("0", "-0.01", "1.5", "NaN", None):
        before = store.settings()
        r = client.put("/settings", json={"price_move_threshold_pct": bad})
        assert r.status_code == 422 and "price_move_threshold_pct" in r.text and store.settings() == before


def test_the_threshold_survives_a_restart_without_a_settings_column(store, tmp_path):
    if isinstance(store, InMemoryStore):
        pytest.skip("InMemoryStore keeps nothing across a restart by design")
    from api.store_sql import SETTINGS_FIELDS, SqlStore, settings_t
    assert "price_move_threshold_pct" not in SETTINGS_FIELDS
    assert "price_move_threshold_pct" not in settings_t.c
    assert client.put("/settings", json={"price_move_threshold_pct": "0.075"}).status_code == 200
    again = SqlStore(store.url, owner_phone=OWNER)
    try:
        assert again.settings().price_move_threshold_pct == D("0.075")
    finally:
        again.close()


# ================================================================ price history (stores + migration)
SEED_HISTORY = [("MS angle", "2026-09", "77.10"), ("MS angle", "2026-10", "78.40"), ("MS angle", "2026-11", "77.90")]


def test_the_seed_price_history_is_stored_exactly_with_its_source(store):
    got = store.price_history()
    assert [(h["material"], h["month"], str(h["avg_rate_per_kg"])) for h in got] == SEED_HISTORY
    assert {h["source"] for h in got} == {"seed:steel_brackets.json"}
    assert all(isinstance(h["avg_rate_per_kg"], D) for h in got)


def test_a_database_seeded_before_price_history_gets_it_once_and_keeps_everything_else(tmp_path):
    from sqlalchemy import delete
    from api.store_sql import SqlStore, meta, price_history
    url = f"sqlite:///{(tmp_path / 'old.db').as_posix()}"
    s = SqlStore(url, owner_phone=OWNER)
    s.seed()
    s.save_settings(s.settings().model_copy(update={"floor_pct": D("0.16")}))  # the owner's own setting
    price_history.drop(s.engine)  # what a pre-T3.5 database looks like
    with s._write() as c:
        c.execute(delete(meta).where(meta.c.key.like("seed_price_history:%") | meta.c.key.like("settings.%")))
    rates_before = s.rates_for("MS angle")
    s.close()
    again = SqlStore(url, owner_phone=OWNER)  # creates the missing table only; no SchemaMismatchError
    try:
        assert again.price_history() == []
        again.seed()
        again.seed()  # once only
        assert [(h["month"], str(h["avg_rate_per_kg"])) for h in again.price_history()] == \
            [(m, v) for _, m, v in SEED_HISTORY]
        assert again.settings().floor_pct == D("0.16")  # not re-seeded
        assert again.settings().price_move_threshold_pct == D("0.05")  # no stored value = the default
        assert [r.id for r in again.rates_for("MS angle")] == [r.id for r in rates_before]
    finally:
        again.close()


def test_seed_price_history_rows_are_never_guessed():
    from agent.store import seed_price_history
    for bad in ({"material": "MS angle", "month": "2026-13", "avg_rate_per_kg": "77"},
                {"material": "MS angle", "month": "2026-10"},
                {"material": "", "month": "2026-10", "avg_rate_per_kg": "77"},
                {"material": "MS angle", "month": "2026-10", "avg_rate_per_kg": "-1"}):
        with pytest.raises(ValueError):
            seed_price_history([bad], "seed:x")


# ================================================================ GET /alerts
def _stale_rate(s, **over):
    rate = Rate(party_id="s_far", material="MS angle", rate_per_kg_ex_gst=D("80"), gst_pct=D("18"),
                basis=Basis.delivered, quoted_on=date(2026, 11, 1), valid_until=date(2026, 11, 20),
                confirmed_by_owner=True).model_copy(update=over)
    return s.add_rate(rate)


def test_confirmed_stale_rates_are_alerts_fresh_ones_are_not(store):
    got = client.get("/alerts").json()
    (gupta,) = got  # seed: only Gupta's rate (valid till 2026-11-27) is stale on 2026-12-04; moves are under 5%
    assert gupta["kind"] == "stale_rate" and "Gupta" in gupta["message"] and "2026-11-27" in gupta["message"]
    assert gupta["created_at"] == "2026-11-28T00:00:00" and gupta["seen"] is False
    assert client.get("/alerts").json() == got  # deterministic


def test_unconfirmed_and_rejected_rates_never_make_alerts(store):
    _stale_rate(store, confirmed_by_owner=False)
    _stale_rate(store, confirmed_by_owner=False, rejected_by_owner=True)
    assert len(client.get("/alerts").json()) == 1  # still only Gupta's


def test_alerts_are_oldest_first_and_include_freight(store, monkeypatch):
    rid = _stale_rate(store)
    store.add_rate(FreightRate(party_id="t_a", route_from="Raipur", route_to="Pune", trip_rate=D("9000"),
                               capacity_kg=D("1000"), quoted_on=date(2026, 11, 1), valid_until=date(2026, 11, 25),
                               confirmed_by_owner=True))
    got = client.get("/alerts").json()
    assert [a["created_at"][:10] for a in got] == ["2026-11-21", "2026-11-26", "2026-11-28"]
    assert got[0]["id"] == f"stale_rate:{rid}" and "freight" in got[1]["message"]
    monkeypatch.setattr(api.main, "_today", lambda: date(2026, 11, 20))  # valid until today = still fresh
    assert [a["kind"] for a in client.get("/alerts").json()] == []


def test_stale_alerts_cover_every_material_and_filter_on_request(store):
    hr = _stale_rate(store, material="HR sheet")
    assert store.materials() == ["HR sheet", "MS angle"]
    ids = [a["id"] for a in client.get("/alerts").json()]
    assert f"stale_rate:{hr}" in ids and len(ids) == 2
    only = client.get("/alerts", params={"material": "hr SHEET"}).json()
    assert [a["id"] for a in only] == [f"stale_rate:{hr}"]


@pytest.mark.parametrize("threshold,months", [("0.05", []), ("0.017", []), ("0.0169", ["2026-10"]),
                                              ("0.01", ["2026-10"]), ("0.006", ["2026-10", "2026-11"])])
def test_price_moves_come_from_the_stored_history_at_the_threshold(store, threshold, months):
    assert client.put("/settings", json={"price_move_threshold_pct": threshold}).status_code == 200
    moves = [a for a in client.get("/alerts").json() if a["kind"] == "price_move"]
    assert [a["id"] for a in moves] == [f"price_move:MS angle:{m}" for m in months]
    if months:
        first = moves[0]
        assert "up 1.69%" in first["message"] and "Rs 77.10/kg to Rs 78.40/kg" in first["message"]
        assert "seed:steel_brackets.json" in first["message"] and first["created_at"] == "2026-11-01T00:00:00"
    if len(months) == 2:
        assert "down 0.64%" in moves[1]["message"] and moves[1]["created_at"] == "2026-12-01T00:00:00"
    all_alerts = client.get("/alerts").json()
    assert all_alerts == sorted(all_alerts, key=lambda a: (a["created_at"], a["id"]))


def test_price_moves_follow_the_material_filter(store):
    client.put("/settings", json={"price_move_threshold_pct": "0.01"})
    assert [a["kind"] for a in client.get("/alerts", params={"material": "HR sheet"}).json()] == []
    assert "price_move" in [a["kind"] for a in client.get("/alerts", params={"material": "ms angle"}).json()]
