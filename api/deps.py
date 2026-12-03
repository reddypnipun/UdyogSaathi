"""Wiring: store, LLM, registry, and the function that runs the agent on an event. OWNER: Tarang.

USE_FAKE_LLM=1 runs everything with no API key (scripted FakeLLM): handy for UI work.
Day 1-2: InMemoryStore seeded from engine/seed. Day 3 (T3.1): swap to SqlStore (same protocol).
"""
from __future__ import annotations

import json
import os
from datetime import date
from functools import lru_cache
from pathlib import Path

from agent.loop import run_agent
from agent.registry import build_registry
from agent.store import InMemoryStore
from shared.models import FreightRate, Party, Rate, Recipe, Settings

SEED = Path(__file__).parent.parent / "engine" / "seed" / "steel_brackets.json"


def _seeded_store() -> InMemoryStore:
    d = json.loads(SEED.read_text(encoding="utf-8"))
    clean = lambda row: {k: v for k, v in row.items() if not k.startswith("_")}  # noqa: E731
    s = InMemoryStore(
        parties=[Party(**clean(p)) for p in d["parties"]],
        recipes=[Recipe(**r) for r in d["recipes"]],
        settings=Settings(**d["settings"], owner_phone=os.getenv("OWNER_PHONE", "")),
    )
    for r in d["rates"]:
        s.add_rate(Rate(**clean(r)))
    for f in d["freight_rates"]:
        s.add_rate(FreightRate(**clean(f)))
    return s


@lru_cache
def get_store():
    return _seeded_store()  # TODO(Tarang, T3.1): return SqlStore(os.environ["DATABASE_URL"])


@lru_cache
def get_llm():
    if os.getenv("USE_FAKE_LLM") == "1":
        from agent.llm import FakeLLM
        return FakeLLM([])  # scripted demo lives in scripts/offline_demo.py
    from agent.llm import ClaudeLLM
    return ClaudeLLM()


@lru_cache
def get_registry():
    return build_registry()


def process_event(event):
    """Run the agent synchronously. Fine for the demo; move to a background task if a run takes > 10 s."""
    return run_agent(event, get_store(), get_llm(), get_registry())
