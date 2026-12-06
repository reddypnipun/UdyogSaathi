"""Live P2.3 check: run the agent loop with the real GeminiLLM on one demo message. OWNER: Pallavi.

    python -m scripts.live_loop supplier|transporter|enquiry|buyer|voice [sample.m4a]

buyer: the raw buyer WhatsApp message (extract_enquiry -> create_enquiry -> cost_enquiry -> notify_owner ->
draft_quote). voice: a supplier voice note from samples/voice/ (git-ignored; default VoiceSample1.m4a), read
with LOCAL_MEDIA_ENABLED=1 and the STT provider in .env (STT_PROVIDER, STT_API_KEY).

Needs GEMINI_API_KEY in .env. Not part of pytest. WhatsApp stays in dry run.
No HTTP retries: the free tier allows about 5 requests a minute and one message takes about 5 calls,
so a 429 ends the run (status error) and this script exits with code 2. Wait a minute between messages.
Prints the trace with seconds per step, total seconds, the slowest step, the owner messages, approvals, and whether stage_rate got the extract_quote draft unchanged.
"""
from __future__ import annotations

import os
import sys
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")  # before importing agent.llm: it reads model ids from env at import time
os.environ.setdefault("WHATSAPP_DRY_RUN", "1")
os.environ.setdefault("LOCAL_MEDIA_ENABLED", "1")  # voice mode reads samples/voice/<file> (development only)

from agent.llm import CHAT_MODEL, GeminiLLM  # noqa: E402
from agent.loop import run_agent  # noqa: E402
from agent.registry import build_registry  # noqa: E402
from api.deps import _seeded_store  # noqa: E402
from scripts.live_timing import label, slowest, step_seconds  # noqa: E402
from shared.models import AgentEvent, Channel, Enquiry, EventKind, RawInput  # noqa: E402

NOW = datetime(2026, 12, 8, 10, 0)
MESSAGES = {
    "supplier": ("s_sharma", "MS angle 84 rupaye 20 paise kilo, GST alag, delivered"),
    "transporter": ("t_a", "Mandi to Ludhiana 1800 per trip, loading unloading 200 total"),
    "buyer": ("b_auto", "500 MS brackets chahiye, Pune ke liye apna truck bhejenge, 10 din mein. 120 rupaye piece?"),
}
VOICE_PARTY, VOICE_SAMPLE = "s_sharma", "VoiceSample1.m4a"


class CountingLLM(GeminiLLM):
    """GeminiLLM without retries (stop at the first 429) that counts every call."""

    def __init__(self) -> None:
        from google import genai
        from google.genai import types

        key = os.getenv("GEMINI_API_KEY")
        if not key:
            raise SystemExit("GEMINI_API_KEY is not set in .env")
        self.client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=60_000))
        self.n = 0

    def chat(self, *a, **k):
        self.n += 1
        return super().chat(*a, **k)

    def extract(self, *a, **k):
        self.n += 1
        return super().extract(*a, **k)


def make_event(which: str, store, sample: str = VOICE_SAMPLE) -> AgentEvent:
    if which in MESSAGES:
        party, text = MESSAGES[which]
        return AgentEvent(id=f"live_{which}", kind=EventKind.inbound_message, party_id=party, text=text,
                          created_at=NOW)
    if which == "enquiry":
        store.add_enquiry(Enquiry(id="enq_demo", buyer_id="b_auto", product="steel bracket", qty=500, place="Pune",
                                  freight_payer="seller", outbound_freight_per_piece=Decimal("0"),
                                  buyer_price=Decimal("120"), created_at=NOW))
        return AgentEvent(id="live_enquiry", kind=EventKind.enquiry_created, enquiry_id="enq_demo", created_at=NOW)
    if which == "voice":
        store.raw["raw_live_voice"] = RawInput(id="raw_live_voice", party_id=VOICE_PARTY, channel=Channel.voice,
                                               media_id=f"local:{sample}", received_at=NOW)
        return AgentEvent(id="live_voice", kind=EventKind.inbound_message, party_id=VOICE_PARTY,
                          raw_input_id="raw_live_voice", created_at=NOW)
    raise SystemExit(f"unknown message {which!r}; use supplier, transporter, enquiry, buyer or voice")


def draft_diff(steps) -> dict | None:
    """Fields the model changed between the extract_quote result and the stage_rate input (None: no pair)."""
    ext = [x.payload.get("data") for x in steps if x.type.value == "tool_result" and x.name == "extract_quote"]
    stg = [x.payload.get("input", {}).get("draft") for x in steps
           if x.type.value == "tool_call" and x.name == "stage_rate"]
    if not ext or not stg:
        return None
    a, b = ext[0] or {}, stg[0] or {}
    return {k: (a.get(k), b.get(k)) for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)}


def main(which: str, sample: str = VOICE_SAMPLE) -> int:
    store, reg, llm = _seeded_store(), build_registry(), CountingLLM()
    event = make_event(which, store, sample)
    t0 = time.perf_counter()
    run = run_agent(event, store, llm, reg)
    total = time.perf_counter() - t0
    steps = [x for x in store.steps if x.run_id == run.id]
    print(f"=== {which}: {run.id} {run.status}  model {CHAT_MODEL}  gemini calls {llm.n}  "
          f"tokens in/out {run.input_tokens}/{run.output_tokens}  total {total:.1f}s")
    for st, sec in zip(steps, step_seconds(run.started_at, steps)):
        print(f"  {st.idx:>2} {sec:>5.1f}s {st.type.value:<18} {st.summary}")
    if (slow := slowest(run.started_at, steps)) is not None:
        print(f"SLOWEST: step {slow[0].idx} ({label(slow[0])}) {slow[1]:.1f}s of {total:.1f}s")
    for m in store.owner_outbox:
        print(f"  -> OWNER: {m}")
    for a in store.approvals.values():
        print(f"  APPROVAL {a.id} [{a.status.value}] -> {a.to_party_id}: {a.preview_text}")
    print("FINAL:", run.final_text)
    diff = draft_diff(steps)
    if diff is not None:
        print("stage_rate draft unchanged:", "yes" if not diff else f"NO, changed {diff}")
    for st in steps:
        if st.type.value == "tool_result":
            print(f"  RESULT {st.name}: {st.payload}")
    llm_failed = any(st.type.value == "error" and st.name == "llm" for st in steps)
    return 2 if llm_failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "supplier", *sys.argv[2:3]))
