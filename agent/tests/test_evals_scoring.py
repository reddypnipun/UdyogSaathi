"""Offline tests for the eval scoring (agent/evals/run_evals.py). No API key. OWNER: Pallavi."""
from agent.evals.run_evals import score_case, summary, written_numbers

T01 = {"id": "t01", "text": "Mandi to Ludhiana 1800 per trip, loading unloading 200 total",
       "expect": {"rate": "1800", "unit": "trip", "loading_charge": "200", "unloading_charge": "0"}}
Q04 = {"id": "q04", "text": "aaj ka rate 82", "expect": {"rate": "82", "missing_includes": ["unit", "basis"]}}


def test_right_answer_passes_with_decimal_forms():
    d = {"rate": "1800.00", "unit": "trip", "loading_charge": "200", "unloading_charge": "0"}
    r = score_case(T01, d)
    assert r["passed"] and r["right"] == 4 and not r["invented"]


def test_double_counted_charge_is_a_miss():
    d = {"rate": "1800", "unit": "trip", "loading_charge": "200", "unloading_charge": "200"}
    r = score_case(T01, d)
    assert not r["passed"] and r["right"] == 3


def test_filled_default_is_invented():
    r = score_case(Q04, {"rate": "82", "unit": "kg", "basis": None, "gst_pct": "18", "missing_fields": ["basis"]})
    assert not r["passed"]
    assert any(v.startswith("unit=") for v in r["invented"])
    assert any(v.startswith("gst_pct=") for v in r["invented"])  # 18 is not in the message


def test_paise_and_tonnes_are_not_invented():
    assert {__import__("decimal").Decimal("84.2")} <= written_numbers("MS angle 84 rupaye 20 paise kilo")
    case = {"id": "x", "text": "9 ton gaadi 2200 per trip", "expect": {}}
    assert score_case(case, {"truck_capacity_kg": "9000", "rate": "2200"})["invented"] == []


def test_summary_counts():
    rs = [score_case(T01, {"rate": "1800", "unit": "trip", "loading_charge": "200", "unloading_charge": "0"}),
          score_case(Q04, {"rate": "82", "unit": "kg"})]
    table = summary(rs, 7)
    assert "5/6" in table and "| invented values | 1 |" in table and "1/2 (of 7 cases)" in table
