"""Extraction accuracy on cases.jsonl. OWNER: Pallavi. Needs a real API key (costs a little).

    python -m agent.evals.run_evals            # prints per-field accuracy
Target by Day 3 12:00: >= 90% of fields right on 20+ cases, 0 invented values.
"""
import json
from decimal import Decimal
from pathlib import Path

from agent.llm import ClaudeLLM
from shared.models import EnquiryDraft, QuoteDraft


def main():
    llm = ClaudeLLM()
    prompts = Path(__file__).parent.parent / "prompts"
    ok = total = 0
    for line in (Path(__file__).parent / "cases.jsonl").read_text(encoding="utf-8").splitlines():
        case = json.loads(line)
        if case["kind"] == "quote":
            out = llm.extract(QuoteDraft, (prompts / "extract_quote.md").read_text(encoding="utf-8"),
                              f"party_kind: {case['party_kind']}\n\n{case['text']}")
        else:
            out = llm.extract(EnquiryDraft, (prompts / "extract_enquiry.md").read_text(encoding="utf-8"), case["text"])
        d = out.model_dump(mode="json")
        for k, v in case["expect"].items():
            total += 1
            if k == "missing_includes":
                good = set(v) <= set(d.get("missing_fields", [])) | {f for f in v if d.get(f) in (None, "unknown")}
            elif isinstance(v, str) and d.get(k) is not None and k in ("rate", "buyer_price", "loading_charge", "unloading_charge"):
                good = Decimal(str(d[k])) == Decimal(v)
            else:
                good = d.get(k) == v
            ok += good
            if not good:
                print(f"MISS {case['id']}.{k}: expected {v!r}, got {d.get(k)!r}")
    print(f"field accuracy: {ok}/{total} = {ok / max(total, 1):.0%}")


if __name__ == "__main__":
    main()
