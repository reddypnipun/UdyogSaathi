"""Speech-to-text for Hindi / Hinglish / English voice notes. OWNER: Pallavi.

Pluggable: STT_PROVIDER=fake|<provider>. Choose the provider on Day 1 (P1.3) after testing
5 real Hinglish voice notes; keep 'fake' working for tests and the offline demo.
"""
from __future__ import annotations

import os


def transcribe_raw_input(raw, ctx) -> dict:
    provider = os.getenv("STT_PROVIDER", "fake")
    if provider == "fake":
        # Offline demo: transcripts live next to the fixtures, keyed by media_id
        from agent.evals.fixtures import FAKE_TRANSCRIPTS
        return {"transcript": FAKE_TRANSCRIPTS.get(getattr(raw, "media_id", ""), ""), "language": "hi-en"}
    raise NotImplementedError(f"P2.1: STT provider '{provider}' not wired yet")
