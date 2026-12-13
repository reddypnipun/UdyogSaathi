"""Wiring: store, LLM, registry, and the function that runs the agent on an event. OWNER: Tarang.

USE_FAKE_LLM=1 runs everything with no API key (scripted FakeLLM): handy for UI work.

Store (T3.1): DATABASE_URL unset or empty -> InMemoryStore seeded from engine/seed (lost on restart).
DATABASE_URL set (sqlite:///... or postgresql://...) -> SqlStore on that database, seeded once (seed() is
idempotent and never overwrites a row). A configured database that fails to open, has an older schema or fails to
seed raises StoreInitError: there is NO fallback to memory, so data never silently goes to a store that forgets it.
One store per process, created once under a lock (the app's startup does it before serving), closed at shutdown.

Execution modes (Batch 5.3b, api.workspace_context): everything above is LOCAL mode, the default and unchanged.
In HOSTED mode get_store() returns the current request's workspace store (set by WorkspaceContextMiddleware) or
raises WorkspaceContextMissing; it never opens, returns or falls back to the local singleton or DATABASE_URL. Agent
runs, the LLM and owner notifications still use process-global configuration (UNIT_NAME, OWNER_PHONE, WhatsApp), so
they are refused in hosted mode until their workspace-scoped versions exist.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from functools import lru_cache
from pathlib import Path

from agent.loop import run_agent
from agent.registry import build_registry
from agent.store import InMemoryStore, seed_price_history
from api import workspace_context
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
        price_history=seed_price_history(d.get("price_history", []), f"seed:{SEED.name}"),
    )
    for r in d["rates"]:
        s.add_rate(Rate(**clean(r)))
    for f in d["freight_rates"]:
        s.add_rate(FreightRate(**clean(f)))
    return s


class StoreInitError(RuntimeError):
    """The configured store could not start. The message never contains the database URL or its password."""


_store = None
_store_lock = threading.Lock()


def _open_store():
    url = (os.getenv("DATABASE_URL") or "").strip()
    if not url:
        return _seeded_store()
    from api import store_sql
    s = None
    try:
        s = store_sql.SqlStore(url, owner_phone=os.getenv("OWNER_PHONE", ""))  # owner = configuration, never stored
        s.seed()
        return s
    except store_sql.SchemaMismatchError as e:  # our own message: names tables, never the URL
        raise StoreInitError(f"DATABASE_URL is set but the database cannot be used: {e}") from e
    except Exception as e:
        if s is not None:
            s.close()
        # Driver messages and URL parse errors can quote the URL or password, so only the type is kept, and the
        # original exception is not chained (a traceback would print it).
        raise StoreInitError(f"DATABASE_URL is set but the database store failed to start ({type(e).__name__}). "
                             "No fallback to memory; fix the database or unset DATABASE_URL.") from None


def get_store():
    """Local mode: the process's one store. Thread-safe first use: exactly one store is created and seeded. A failure
    leaves no store behind, so the next call tries again and fails (or succeeds) explicitly.
    Hosted mode: the current request's workspace store, or WorkspaceContextMissing / WorkspaceContextClosed."""
    if workspace_context.execution_mode() is workspace_context.ExecutionMode.HOSTED:
        return workspace_context.require_scope().store
    if workspace_context.current_scope() is not None:
        raise workspace_context.WorkspaceContextConflict("a workspace context exists in local mode")
    return _local_store()


def _local_store():
    global _store
    s = _store
    if s is not None:
        return s
    with _store_lock:
        if _store is None:
            _store = _open_store()
        return _store


def close_store() -> None:
    """Shutdown: forget the store and release its database connections (SqlStore.close). Safe to call twice."""
    global _store
    with _store_lock:
        s, _store = _store, None
    close = getattr(s, "close", None)
    if close is not None:
        close()


class AgentUnavailable(RuntimeError):
    """The agent cannot run: its LLM client is not configured or could not start. The message is ours (no key, no
    provider text, no traceback) and is what the API returns with HTTP 503."""


AGENT_UNAVAILABLE = ("The agent is not available: its AI model is not configured on the server "
                     "(set GEMINI_API_KEY, or USE_FAKE_LLM=1 for offline work).")


@lru_cache
def _real_llm():
    """The Gemini client, created once. Never falls back to FakeLLM. A failure is not cached: the next call retries."""
    if not (os.getenv("GEMINI_API_KEY") or "").strip():
        raise AgentUnavailable(AGENT_UNAVAILABLE)
    from agent.llm import ClaudeLLM
    try:
        return ClaudeLLM()
    except Exception as e:  # noqa: BLE001 - client construction only; the type is kept, the message never
        log.error("LLM client could not start (%s)", type(e).__name__)
        raise AgentUnavailable(f"The agent is not available: its AI model client could not start "
                               f"({type(e).__name__}).") from None


def _offline_llm_class():
    from agent.llm import FakeLLM, LLMTurn

    class OfflineLLM(FakeLLM):
        """USE_FAKE_LLM=1 for the API (offline dashboard work): stateless, so one instance serves every run.
        enquiry_created -> call cost_enquiry once (the engine computes everything, law 1), then end the turn;
        any other event -> end the turn at once, as the empty FakeLLM did. Never drafts or sends anything."""

        def __init__(self):
            super().__init__([])

        def chat(self, system, messages, tools):
            self.calls.append({"messages": messages, "tools": [t["name"] for t in tools]})
            first = messages[0]["content"] if messages and isinstance(messages[0].get("content"), str) else ""
            eid = next((ln.split(":", 1)[1].strip() for ln in first.splitlines() if ln.startswith("ENQUIRY ID:")),
                       None)
            if (len(messages) == 1 and first.startswith("EVENT: enquiry_created") and eid
                    and "cost_enquiry" in self.calls[-1]["tools"]):
                use = {"id": "toolu_offline_cost", "name": "cost_enquiry", "input": {"enquiry_id": eid}}
                return LLMTurn("tool_use", [{"type": "tool_use", **use}], "", [use])
            text = "done"
            if first.startswith("EVENT: enquiry_created") and eid:
                costed = False
                if len(messages) == 3 and all(isinstance(m, dict) for m in messages[1:]):
                    calls, results = messages[1].get("content"), messages[2].get("content")
                    if (isinstance(calls, list) and len(calls) == 1 and isinstance(calls[0], dict)
                            and calls[0].get("type") == "tool_use"
                            and calls[0].get("name") == "cost_enquiry"
                            and calls[0].get("id") == "toolu_offline_cost"
                            and calls[0].get("input") == {"enquiry_id": eid}
                            and isinstance(results, list) and len(results) == 1
                            and isinstance(results[0], dict)
                            and results[0].get("type") == "tool_result"
                            and results[0].get("tool_use_id") == calls[0]["id"]
                            and results[0].get("is_error") is False
                            and isinstance(results[0].get("content"), str)):
                        try:
                            payload = json.loads(results[0]["content"])
                        except (KeyError, TypeError, ValueError):
                            payload = None
                        costed = (isinstance(payload, dict) and payload.get("ok") is True
                                  and isinstance(payload.get("data"), dict)
                                  and payload["data"].get("enquiry_id") == eid)
                text = ("Costed offline (no AI model): open the costing on the dashboard." if costed
                        else "Offline costing could not be completed: check the enquiry on the dashboard.")
            return LLMTurn("end_turn", [{"type": "text", "text": text}], text)

    return OfflineLLM


@lru_cache
def _fake_llm():
    return _offline_llm_class()()  # the full scripted demo lives in scripts/offline_demo.py


def get_llm():
    """USE_FAKE_LLM=1: the scripted FakeLLM (tests, offline). Otherwise Gemini, or AgentUnavailable.
    Refused in hosted mode (no provider client is created or called)."""
    workspace_context.refuse_in_hosted("the agent's AI model")
    return _fake_llm() if os.getenv("USE_FAKE_LLM") == "1" else _real_llm()


def require_agent() -> None:
    """Raise AgentUnavailable unless the agent can run. Routes call it BEFORE writing anything the agent is meant to
    handle (a simulated message, a new enquiry), so a misconfigured server stores nothing it then cannot process.
    Not for owner decisions: approvals and rate decisions never depend on the agent.
    Hosted mode: HostedOperationRefused, also before anything is written."""
    workspace_context.refuse_in_hosted("agent execution")
    if os.getenv("USE_FAKE_LLM") != "1":
        _real_llm()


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
    takes > 10 s.
    Hosted mode: refused before the store, the LLM or the agent is touched (the agent's business identity and the
    owner notifications are still process-global)."""
    workspace_context.refuse_in_hosted("agent execution")
    rec = RunRecordingStore(get_store())
    run = run_agent(event, rec, get_llm(), get_registry())
    try:
        from api import whatsapp
        whatsapp.deliver_run_notifications(rec._store, rec.owner_texts, rec.staged_rates, rec.new_approvals)
    except Exception as e:  # noqa: BLE001 - notifications are best effort; the run and its records stand
        log.error("owner notifications failed after run %s: %s", getattr(run, "id", "?"), type(e).__name__)
    return run
