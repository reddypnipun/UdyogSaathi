"""Extraction accuracy on cases.jsonl. OWNER: Pallavi. Needs a real API key (costs a little).

    python -m agent.evals.run_evals            # all cases: per-case results, then the summary table
    python -m agent.evals.run_evals s04 t03    # only these ids (e.g. the rest after a 429)

Target by Day 3 12:00: >= 90% of fields right on 20+ cases, 0 invented values.
One Gemini request per case, EVAL_PACE_S seconds apart (default 13: under the free tier's 5 requests/minute).
No HTTP retries: the first 429 or API_KEY_INVALID stops the run and the table covers the cases done so far.

Case format (one JSON object per line):
  expect       field -> value. "missing_includes": names that must be empty or in missing_fields.
  expect_null  fields that must come back empty (null / "unknown"); a value there is a miss AND invented.
  message_date optional; sent as the "message date:" line exactly like extract_quote does live. For an enquiry
               it is the day the deadline is counted from ("10 din mein" -> message_date + 10), in code, like live.
Numbers compare as Decimals (82.5 == 82.50). Text fields (material, size, grade, route) compare loosely:
lower case, and the words of one must all appear in the other ("SS sheet" ~ "SS 304 sheet").

invented = a value the message does not support: a field the case expects empty that came back filled, or a
number field the case does not list whose number is not written in the message (allowed: tonnes -> kg for
truck capacity, "84 rupaye 20 paise" -> 84.20).
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from agent.guardrails import numbers_in

CASES = Path(__file__).parent / "cases.jsonl"
PROMPTS = Path(__file__).parent.parent / "prompts"
DECIMAL_FIELDS = ("rate", "buyer_price", "loading_charge", "unloading_charge", "waiting_charge", "gst_pct",
                  "truck_capacity_kg")
NUMBER_FIELDS = DECIMAL_FIELDS + ("payment_terms_days", "qty")
TEXT_FIELDS = ("material", "grade", "size", "route_from", "route_to", "product", "place")
EMPTY = (None, "", "unknown", [])


def _words(s: str) -> set[str]:
    s = s.lower().replace("×", "x")
    s = re.sub(r"\s*x\s*", "x", s)  # "40 x 40" -> "40x40"
    s = re.sub(r"(\d)\s*mm\b", r"\1mm", s)
    return set(re.findall(r"[a-z0-9.]+", s))


def same(field: str, exp, got) -> bool:
    if exp in EMPTY or got in EMPTY:
        return (exp in EMPTY) == (got in EMPTY)
    if field in DECIMAL_FIELDS:
        a, b = _dec(exp), _dec(got)
        return a is not None and a == b
    if field in TEXT_FIELDS:
        a, b = _words(str(exp)), _words(str(got))
        return bool(a) and bool(b) and (a <= b or b <= a)
    return exp == got


def _dec(v) -> Decimal | None:
    try:
        return Decimal(str(v)).normalize()
    except (InvalidOperation, ValueError):
        return None


def written_numbers(text: str) -> set[Decimal]:
    """Numbers in the message, plus "84 rupaye 20 paise" read as 84.20."""
    nums = set(numbers_in(text))
    for a, b in re.findall(r"(\d+)\s*(?:rupaye|rupees|rs)\s*(\d{1,2})\s*paise", text, flags=re.I):
        nums.add((Decimal(a) + Decimal(b) / 100).normalize())
    return nums


def invented_values(case: dict, d: dict) -> list[str]:
    out = []
    expect_empty = list(dict.fromkeys(case["expect"].get("missing_includes", []) + case.get("expect_null", [])))
    for f in expect_empty:
        if d.get(f) not in EMPTY:
            out.append(f"{f}={d.get(f)!r} (expected empty)")
    said = written_numbers(case["text"])
    for f in NUMBER_FIELDS:
        if f in case["expect"] or f in expect_empty:  # scored above or by the expectation itself
            continue
        n = _dec(d.get(f)) if d.get(f) is not None else None
        if n is None:
            continue
        if n in said:
            continue
        if f == "truck_capacity_kg" and (n / 1000).normalize() in said:
            continue
        out.append(f"{f}={d.get(f)!r} (not in message)")
    return out


def score_case(case: dict, d: dict) -> dict:
    """Compare one extraction with the case. Returns right/total fields, the misses and the invented values."""
    right, misses = 0, []
    for k, v in case["expect"].items():
        if k == "missing_includes":
            good = set(v) <= set(d.get("missing_fields", [])) | {f for f in v if d.get(f) in EMPTY}
        else:
            good = same(k, v, d.get(k))
        right += good
        if not good:
            misses.append(f"{k}: expected {v!r}, got {d.get(k)!r}")
    for f in case.get("expect_null", []):
        good = d.get(f) in EMPTY
        right += good
        if not good:
            misses.append(f"{f}: expected empty, got {d.get(f)!r}")
    invented = invented_values(case, d)
    total = len(case["expect"]) + len(case.get("expect_null", []))
    return {"id": case["id"], "right": right, "total": total, "misses": misses,
            "invented": invented, "passed": not misses and not invented}


def summary(results: list[dict], n_cases: int) -> str:
    right = sum(r["right"] for r in results)
    total = sum(r["total"] for r in results)
    invented = sum(len(r["invented"]) for r in results)
    passed = sum(r["passed"] for r in results)
    pct = f"{right / total:.0%}" if total else "-"
    return "\n".join([
        "| metric          | result |",
        "|-----------------|--------|",
        f"| fields right    | {right}/{total} = {pct} |",
        f"| invented values | {invented} |",
        f"| cases passed    | {passed}/{len(results)} (of {n_cases} cases) |",
    ])


def _is_quota(e: Exception) -> bool:
    return getattr(e, "code", None) == 429 or "429" in str(e)[:40]


def stop_reason(e: Exception) -> str | None:
    """Why this error should stop the whole run (every later case would fail the same way), or None."""
    if _is_quota(e):
        m = re.search(r"quotaId': '([^']+)'", str(e))
        return f"rate limit (429, {m.group(1) if m else 'quota not named'})"
    if "API_KEY_INVALID" in str(e):
        return "API key not valid (API_KEY_INVALID): check GEMINI_API_KEY in .env"
    return None


def _case_date(case: dict) -> date | None:
    return date.fromisoformat(case["message_date"]) if case.get("message_date") else None


def quote_text(case: dict) -> str:
    """The extract model's input, built exactly like agent/tools/read_tools.extract_quote builds it live."""
    from agent.tools.read_tools import quote_input
    return quote_input(case["party_kind"], case["text"], _case_date(case))


def main(argv: list[str]) -> int:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")

    from agent.llm import EXTRACT_MODEL, GeminiLLM
    from agent.tools.read_tools import enquiry_draft
    from shared.models import QuoteDraft

    llm = GeminiLLM(retries=False)
    pace = float(os.getenv("EVAL_PACE_S", "13"))
    cases = [json.loads(line) for line in CASES.read_text(encoding="utf-8").splitlines() if line.strip()]
    if argv:
        cases = [c for c in cases if c["id"] in argv]
    print(f"model {EXTRACT_MODEL}, {len(cases)} cases, {pace:.0f}s apart")
    results = []
    for i, case in enumerate(cases):
        if i:
            time.sleep(pace)
        try:
            if case["kind"] == "quote":
                out = llm.extract(QuoteDraft, (PROMPTS / "extract_quote.md").read_text(encoding="utf-8"),
                                  quote_text(case))
            else:
                out = enquiry_draft(llm, case["text"], _case_date(case))
        except Exception as e:  # noqa: BLE001
            reason = stop_reason(e)
            if reason:
                print(f"STOP at {case['id']}: {reason}. Results below cover the cases before it.")
                break
            r = {"id": case["id"], "right": 0, "total": len(case["expect"]) + len(case.get("expect_null", [])),
                 "invented": [], "passed": False,
                 "misses": [f"extraction failed: {type(e).__name__}"]}
        else:
            r = score_case(case, out.model_dump(mode="json"))
        results.append(r)
        status = "PASS" if r["passed"] else "FAIL"
        print(f"{status} {r['id']}: {r['right']}/{r['total']}"
              + "".join(f"\n     MISS {m}" for m in r["misses"])
              + "".join(f"\n     INVENTED {v}" for v in r["invented"]))
    print()
    print(summary(results, len(cases)))
    return 0 if len(results) == len(cases) else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
