"""Offline tests for the eval scoring (agent/evals/run_evals.py). No API key. OWNER: Pallavi."""
from agent.evals.run_evals import score_case, stop_reason, summary, written_numbers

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


def test_expect_null_field_filled_is_a_miss_and_invented():
    case = {"id": "s04", "text": "aaj ka rate 82", "expect": {"rate": "82"}, "expect_null": ["unit", "gst_mode"]}
    r = score_case(case, {"rate": "82", "unit": "kg", "gst_mode": "unknown"})
    assert r["total"] == 3 and r["right"] == 2
    assert r["invented"] == ["unit='kg' (expected empty)"]


def test_text_fields_compare_loosely():
    case = {"id": "s15", "text": "SS 304 sheet 1,98,500/ton", "expect": {"material": "SS sheet", "size": "40x40x5",
                                                                        "rate": "198500"}}
    r = score_case(case, {"material": "SS 304 Sheet", "size": "40 x 40 x 5", "rate": "198500.00"})
    assert r["passed"]


def test_message_date_line_matches_the_live_tool():
    from agent.evals.run_evals import quote_text
    case = {"party_kind": "supplier", "text": "Friday tak valid", "message_date": "2026-12-02"}
    assert quote_text(case) == "party_kind: supplier\nmessage date: 2026-12-02 (Wednesday)\n\nFriday tak valid"


def test_cases_file_is_valid_and_has_no_duplicates():
    import json

    from agent.evals.run_evals import CASES
    from shared.models import EnquiryDraft, QuoteDraft
    cases = [json.loads(line) for line in CASES.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(cases) >= 25
    assert len({c["id"] for c in cases}) == len(cases)
    assert len({" ".join(c["text"].lower().split()) for c in cases}) == len(cases)
    for c in cases:
        exp = {k: v for k, v in c["expect"].items() if k != "missing_includes"}
        if c["kind"] == "quote":
            fields = QuoteDraft.model_fields
            QuoteDraft(party_kind=c["party_kind"], **exp)
        else:
            fields = EnquiryDraft.model_fields
            EnquiryDraft(**exp)
        assert set(c.get("expect_null", [])) <= set(fields)
        assert not set(c.get("expect_null", [])) & set(exp)


class _ApiError(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(f"{code} {msg}")
        self.code = code


def test_stop_reason_stops_on_quota_and_bad_key_only():
    quota = _ApiError(429, "RESOURCE_EXHAUSTED. {'quotaId': 'GenerateRequestsPerMinute'}")
    bad_key = _ApiError(400, "INVALID_ARGUMENT. {'reason': 'API_KEY_INVALID'}")
    other = _ApiError(400, "INVALID_ARGUMENT. {'message': 'schema too deep'}")
    assert "GenerateRequestsPerMinute" in stop_reason(quota)
    assert "API_KEY_INVALID" in stop_reason(bad_key)
    assert stop_reason(other) is None
