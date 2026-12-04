"""Extraction eval: run extract_quote on agent/tests/fixtures/extract_cases.json. OWNER: Pallavi.

    python -m scripts.eval_extract            # all cases
    python -m scripts.eval_extract s04 t03    # only these ids

Needs GEMINI_API_KEY in .env (costs a little). NOT part of pytest.

It calls the real tool, agent.tools.read_tools.extract_quote, so the deterministic missing-field check is included.
A case's message_date becomes the event's created_at, so the tool adds the "message date:" line itself,
exactly as it does live.

Scoring
- Each case is scored on the fields that matter for its party_kind. Fields not in "expect" are expected null
  (gst_mode: "unknown").
- Numbers: Decimal equality (82.5 == 82.50). Text (material, size, route...): case/space-insensitive, and the
  words of one must all appear in the other ("SS sheet" ~ "SS 304 sheet").
- "invented": the model filled a field the message never gave (expected null, got a value). Target is 0.
  Fields outside the scored set are checked for invented values too.
- missing_fields: every name in "missing_must_include" must be in the returned missing_fields.
"""
from __future__ import annotations

import json
import re
import sys
import time
from datetime import date, datetime
from datetime import time as time_of_day
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import SimpleNamespace

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")  # before importing agent.llm: it reads model ids from env at import time

from agent.llm import GeminiLLM  # noqa: E402
from agent.tools.read_tools import ExtractIn, extract_quote  # noqa: E402
from shared.models import QuoteDraft  # noqa: E402

CASES = ROOT / "agent" / "tests" / "fixtures" / "extract_cases.json"

SUPPLIER_FIELDS = ["material", "grade", "size", "rate", "unit", "gst_mode", "gst_pct", "basis",
                   "payment_terms_days", "valid_until"]
TRANSPORTER_FIELDS = ["route_from", "route_to", "rate", "unit", "truck_capacity_kg", "loading_charge",
                      "unloading_charge", "waiting_charge", "payment_terms_days", "valid_until"]
ALL_FIELDS = list(dict.fromkeys(SUPPLIER_FIELDS + TRANSPORTER_FIELDS))
TEXT_FIELDS = {"material", "grade", "size", "route_from", "route_to"}
NUM_FIELDS = {"rate", "gst_pct", "truck_capacity_kg", "loading_charge", "unloading_charge", "waiting_charge"}
EMPTY = (None, "", "unknown")


def _words(s: str) -> set[str]:
    s = s.lower().replace("×", "x")
    s = re.sub(r"\s*x\s*", "x", s)  # "40 x 40" -> "40x40"
    s = re.sub(r"(\d)\s*mm\b", r"\1mm", s)
    return set(re.findall(r"[a-z0-9.]+", s))


def same(field: str, exp, got) -> bool:
    if exp in EMPTY or got in EMPTY:
        return (exp in EMPTY) == (got in EMPTY)
    if field in NUM_FIELDS:
        try:
            return Decimal(str(exp)) == Decimal(str(got))
        except InvalidOperation:
            return False
    if field in TEXT_FIELDS:
        a, b = _words(str(exp)), _words(str(got))
        return bool(a) and bool(b) and (a <= b or b <= a)
    return str(exp) == str(got)


def expected_draft(case: dict) -> dict:
    """Fixture expect -> full QuoteDraft dump (validates the fixture against the contract)."""
    return QuoteDraft(party_kind=case["party_kind"], **case["expect"]).model_dump(mode="json")


def run_case(llm, case: dict) -> dict:
    text = case["text"]
    created = datetime.combine(date.fromisoformat(case["message_date"]), time_of_day(10)) \
        if case.get("message_date") else None
    ctx = SimpleNamespace(llm=llm, store=None, event=SimpleNamespace(raw_input_id=None, created_at=created))
    for attempt in range(4):  # free tier is 5 requests/minute: wait as long as the server says, then retry
        try:
            res = extract_quote(ExtractIn(text=text, party_kind=case["party_kind"]), ctx)
            break
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "RESOURCE_EXHAUSTED" not in msg or "per day" in msg or attempt == 3:
                raise  # the daily quota will not come back by waiting a minute
            m = re.search(r"retry in (?:(\d+)h)?(?:(\d+)m)?([\d.]+)s", msg)
            wait = (int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + float(m.group(3)) + 1) if m else 30
            if wait > 120:
                raise
            print(f"    {case['id']}: rate limited, waiting {wait:.0f}s", flush=True)
            time.sleep(wait)
    if not res.ok:
        raise RuntimeError(res.error)
    return res.data


def main(argv: list[str]) -> int:
    cases = json.loads(CASES.read_text(encoding="utf-8"))["cases"]
    if argv:
        cases = [c for c in cases if c["id"] in argv]
    llm = GeminiLLM()

    stats = {f: {"pass": 0, "fail": 0, "invented": 0} for f in ALL_FIELDS + ["missing_fields"]}
    misses: list[str] = []
    errors: list[str] = []
    per_case: list[tuple[str, int, int, int]] = []

    for case in cases:
        exp = expected_draft(case)
        scored = SUPPLIER_FIELDS if case["party_kind"] == "supplier" else TRANSPORTER_FIELDS
        try:
            got = run_case(llm, case)
            err = None
        except Exception as e:  # noqa: BLE001 - one bad case must not stop the eval
            got, err = {}, f"{type(e).__name__}: {str(e)[:160]}"
            misses.append(f"{case['id']}: ERROR (not scored) {err}")
        ok = total = inv = 0
        for f in ALL_FIELDS:
            e, g = exp.get(f), got.get(f)
            if f not in scored:  # not scored, but a value here is still invented
                if not err and e in EMPTY and g not in EMPTY:
                    stats[f]["invented"] += 1
                    inv += 1
                    misses.append(f"{case['id']}.{f}: INVENTED {g!r} (field not relevant for {case['party_kind']})")
                continue
            total += 1
            if not err and same(f, e, g):
                stats[f]["pass"] += 1
                ok += 1
            else:
                stats[f]["fail"] += 1
                if not err:
                    if e in EMPTY:
                        stats[f]["invented"] += 1
                        inv += 1
                        misses.append(f"{case['id']}.{f}: INVENTED {g!r}")
                    else:
                        misses.append(f"{case['id']}.{f}: expected {e!r}, got {g!r}")
        if case.get("missing_must_include"):
            total += 1
            need = set(case["missing_must_include"])
            have = set(got.get("missing_fields") or [])
            if not err and need <= have:
                stats["missing_fields"]["pass"] += 1
                ok += 1
            else:
                stats["missing_fields"]["fail"] += 1
                if not err:
                    misses.append(f"{case['id']}.missing_fields: lacks {sorted(need - have)} (got {sorted(have)})")
        if err:  # an API error says nothing about extraction quality: keep it out of the accuracy
            for f in scored:
                stats[f]["fail"] -= 1
            if case.get("missing_must_include"):
                stats["missing_fields"]["fail"] -= 1
            errors.append(case["id"])
        else:
            per_case.append((case["id"], ok, total, inv))
        mark = "ok " if ok == total and not inv else "ERR" if err else "   "
        print(f"{mark} {case['id']}  {ok:>2}/{total:<2} {case['text'][:70]}", flush=True)

    print("\nPer field")
    print(f"{'field':<20}{'pass':>6}{'fail':>6}{'invented':>10}{'accuracy':>10}")
    print("-" * 52)
    for f, s in stats.items():
        n = s["pass"] + s["fail"]
        if n == 0 and s["invented"] == 0:
            continue
        acc = f"{s['pass'] / n:.0%}" if n else "-"
        print(f"{f:<20}{s['pass']:>6}{s['fail']:>6}{s['invented']:>10}{acc:>10}")

    ok = sum(c[1] for c in per_case)
    total = sum(c[2] for c in per_case)
    invented = sum(c[3] for c in per_case)
    perfect = sum(1 for c in per_case if c[1] == c[2] and not c[3])
    print("-" * 52)
    if misses:
        print("\nMisses")
        for m in misses:
            print("  " + m)
    print(f"\nfield accuracy: {ok}/{total} = {ok / max(total, 1):.1%} | invented values: {invented} | "
          f"perfect cases: {perfect}/{len(per_case)}"
          + (f" | NOT SCORED (API error): {', '.join(errors)}" if errors else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
