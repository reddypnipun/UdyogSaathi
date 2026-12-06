"""Wiring: store, LLM, registry, and the function that runs the agent on an event. OWNER: Tarang.

USE_FAKE_LLM=1 runs everything with no API key (scripted FakeLLM): handy for UI work.
Day 1-2: InMemoryStore seeded from engine/seed. Day 3 (T3.1): swap to SqlStore (same protocol).
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date
from functools import lru_cache
from pathlib import Path

from agent.loop import run_agent
from agent.registry import build_registry
from agent.store import InMemoryStore
from shared.models import FreightRate, Party, Rate, Recipe, Settings

SEED = Path(__file__).parent.parent / "engine" / "seed" / "steel_brackets.json"
log = logging.getLogger(__name__)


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


class RunRecordingStore:
    """One agent run's view of the store (T2.2). Every call goes to the real store; after a call SUCCEEDS it notes
    what the owner must hear about: owner messages, rates staged unconfirmed, approvals created. It keeps references
    only (the store stays the one source of truth) and lives for one run, so runs never see each other's items.
    Uses only AgentStore methods, so it wraps InMemoryStore and a future SqlStore alike."""

    def __init__(self, store):
        self._store = store
        self.owner_texts: list[str] = []
        self.staged_rates: list = []
        self.new_approvals: list = []

    def outbox_owner(self, text, run_id):
        result = self._store.outbox_owner(text, run_id)
        self.owner_texts.append(text)
        return result

    def add_rate(self, rate):
        result = self._store.add_rate(rate)
        if not rate.confirmed_by_owner:
            self.staged_rates.append(rate)
        return result

    def add_approval(self, a):
        result = self._store.add_approval(a)
        self.new_approvals.append(a)
        return result

    def __getattr__(self, name):  # everything else: the real store, unchanged
        return getattr(self._store, name)


def process_event(event):
    """Run the agent synchronously, then tell the owner on WhatsApp what the run produced (dry run by default).
    Delivery happens after the run and can never undo, repeat or break it. Move to a background task if a run
    takes > 10 s."""
    rec = RunRecordingStore(get_store())
    run = run_agent(event, rec, get_llm(), get_registry())
    try:
        from api import whatsapp
        whatsapp.deliver_run_notifications(rec._store, rec.owner_texts, rec.staged_rates, rec.new_approvals)
    except Exception as e:  # noqa: BLE001 - notifications are best effort; the run and its records stand
        log.error("owner notifications failed after run %s: %s", getattr(run, "id", "?"), type(e).__name__)
    return run
