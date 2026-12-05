"""Extraction accuracy on cases.jsonl. OWNER: Pallavi. Needs a real API key (costs a little).

    python -m agent.evals.run_evals            # per-case results, then the summary table

Target by Day 3 12:00: >= 90% of fields right on 20+ cases, 0 invented values.
One Gemini request per case, EVAL_PACE_S seconds apart (default 13: under the free tier's 5 requests/minute).
No HTTP retries: the first 429 stops the run and the table covers the cases done so far.

invented = a value the message does not support: a field the case expects to be missing that came back filled,
or a number field whose number is not written in the message (allowed: tonnes -> kg for truck capacity,
"84 rupaye 20 paise" -> 84.20, unloading 0 next to a combined loading charge).
"""
from __future__ import annotations

import json
import os
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

from agent.guardrails import numbers_in

CASES = Path(__file__).parent / "cases.jsonl"
PROMPTS = Path(__file__).parent.parent / "prompts"
DECIMAL_FIELDS = ("rate", "buyer_price", "loading_charge", "unloading_charge", "waiting_charge", "gst_pct",
                  "truck_capacity_kg")
NUMBER_FIELDS = DECIMAL_FIELDS + ("payment_terms_days", "qty")
EMPTY = (None, "", "unknown", [])


def _dec(v) -> Decimal | None:
    try:
        return Decimal(str(v)).normalize()
    except (InvalidOperation, ValueError):
        return None


def written_numbers(text: str) -> set[Decimal]:
    """Numbers in the message, plus "84 rupaye 20 paise" read as 84.20."""
    import re
    nums = set(numbers_in(text))
    for a, b in re.findall(r"(\d+)\s*(?:rupaye|rupees|rs)\s*(\d{1,2})\s*paise", text, flags=re.I):
        nums.add((Decimal(a) + Decimal(b) / 100).normalize())
    return nums


def invented_values(case: dict, d: dict) -> list[str]:
    out = []
    for f in case["expect"].get("missing_includes", []):
        if d.get(f) not in EMPTY:
            out.append(f"{f}={d.get(f)!r} (expected missing)")
    said = written_numbers(case["text"])
    for f in NUMBER_FIELDS:
        n = _dec(d.get(f)) if d.get(f) is not None else None
        if n is None:
            continue
        if n in said:
            continue
        if f == "truck_capacity_kg" and (n / 1000).normalize() in said:
            continue
        if f == "unloading_charge" and n == 0 and d.get("loading_charge") is not None:
            continue
        out.append(f"{f}={d.get(f)!r} (not in message)")
    return out


def score_case(case: dict, d: dict) -> dict:
    """Compare one extraction with the case. Returns right/total fields, the misses and the invented values."""
    right, misses = 0, []
    for k, v in case["expect"].items():
        if k == "missing_includes":
            good = set(v) <= set(d.get("missing_fields", [])) | {f for f in v if d.get(f) in EMPTY}
        elif k in DECIMAL_FIELDS and isinstance(v, str) and d.get(k) is not None:
            good = _dec(d[k]) == _dec(v)
        else:
            good = d.get(k) == v
        right += good
        if not good:
            misses.append(f"{k}: expected {v!r}, got {d.get(k)!r}")
    invented = invented_values(case, d)
    return {"id": case["id"], "right": right, "total": len(case["expect"]), "misses": misses,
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


def main() -> int:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")

    from agent.llm import EXTRACT_MODEL, GeminiLLM
    from shared.models import EnquiryDraft, QuoteDraft

    llm = GeminiLLM(retries=False)
    pace = float(os.getenv("EVAL_PACE_S", "13"))
    cases = [json.loads(line) for line in CASES.read_text(encoding="utf-8").splitlines() if line.strip()]
    print(f"model {EXTRACT_MODEL}, {len(cases)} cases, {pace:.0f}s apart")
    results = []
    for i, case in enumerate(cases):
        if i:
            time.sleep(pace)
        try:
            if case["kind"] == "quote":
                out = llm.extract(QuoteDraft, (PROMPTS / "extract_quote.md").read_text(encoding="utf-8"),
                                  f"party_kind: {case['party_kind']}\n\n{case['text']}")
            else:
                out = llm.extract(EnquiryDraft, (PROMPTS / "extract_enquiry.md").read_text(encoding="utf-8"),
                                  case["text"])
        except Exception as e:  # noqa: BLE001
            if _is_quota(e):
                print(f"STOP at {case['id']}: rate limit (429). Results below cover the cases before it.")
                break
            r = {"id": case["id"], "right": 0, "total": len(case["expect"]), "invented": [], "passed": False,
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
    raise SystemExit(main())
