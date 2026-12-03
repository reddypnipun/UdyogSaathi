"""The agent's view of the database. INTERFACE OWNER: Tarang (implements SqlStore in api/store_sql.py).

The agent and its tools ONLY talk to storage through this protocol, so:
  - Pallavi can build and test the loop on day 1-2 with InMemoryStore
  - Tarang swaps in SqlStore on day 3 with no agent changes
Add a method here only after telling the team (it is a shared contract).
"""
from __future__ import annotations

import itertools
from datetime import datetime
from typing import Optional, Protocol

from shared.models import (AgentRun, AgentStep, ApprovalRequest, Enquiry, EnquiryResult, FreightRate,
                           MemoryNote, Party, RawInput, Rate, Recipe, Settings)


class AgentStore(Protocol):
    # parties and inputs
    def get_party(self, party_id: str) -> Optional[Party]: ...
    def get_party_by_phone(self, phone: str) -> Optional[Party]: ...
    def get_raw_input(self, raw_id: str) -> Optional[RawInput]: ...
    def recent_messages(self, party_id: str, limit: int = 10) -> list[RawInput]: ...
    # rate book
    def add_rate(self, rate: Rate | FreightRate) -> str: ...
    def rates_for(self, material: str, include_unconfirmed: bool = False) -> list[Rate]: ...
    def freight_rates(self) -> list[FreightRate]: ...
    def recipe_for(self, product: str) -> Optional[Recipe]: ...
    def settings(self) -> Settings: ...
    # enquiries
    def add_enquiry(self, enquiry: Enquiry) -> str: ...
    def get_enquiry(self, enquiry_id: str) -> Optional[Enquiry]: ...
    def save_result(self, result: EnquiryResult) -> None: ...
    def get_result(self, enquiry_id: str) -> Optional[EnquiryResult]: ...
    # memory
    def notes_for(self, party_id: str) -> list[MemoryNote]: ...
    def add_note(self, note: MemoryNote) -> None: ...
    # agent trace + approvals
    def save_run(self, run: AgentRun) -> None: ...
    def add_step(self, step: AgentStep) -> None: ...
    def add_approval(self, a: ApprovalRequest) -> str: ...
    def outbox_owner(self, text: str, run_id: str) -> None: ...  # message to the owner (no approval)
    def new_id(self, prefix: str) -> str: ...


class InMemoryStore:
    """Good enough for tests, evals and the offline demo."""

    def __init__(self, parties=(), rates=(), freight=(), recipes=(), settings: Settings | None = None):
        self.parties = {p.id: p for p in parties}
        self.raw: dict[str, RawInput] = {}
        self.rates: list = list(rates)
        self.freight: list = list(freight)
        self.recipes = {r.product: r for r in recipes}
        self._settings = settings or Settings()
        self.enquiries: dict[str, Enquiry] = {}
        self.results: dict[str, EnquiryResult] = {}
        self.notes: list[MemoryNote] = []
        self.runs: dict[str, AgentRun] = {}
        self.steps: list[AgentStep] = []
        self.approvals: dict[str, ApprovalRequest] = {}
        self.owner_outbox: list[str] = []
        self._ids = itertools.count(1)

    def new_id(self, prefix): return f"{prefix}_{next(self._ids)}"
    def get_party(self, party_id): return self.parties.get(party_id)
    def get_party_by_phone(self, phone): return next((p for p in self.parties.values() if p.phone == phone), None)
    def get_raw_input(self, raw_id): return self.raw.get(raw_id)
    def recent_messages(self, party_id, limit=10):
        return [r for r in self.raw.values() if r.party_id == party_id][-limit:]

    def add_rate(self, rate):
        rate.id = rate.id or self.new_id("rate")
        (self.freight if isinstance(rate, FreightRate) else self.rates).append(rate)
        return rate.id

    def rates_for(self, material, include_unconfirmed=False):
        return [r for r in self.rates if r.material.lower() == material.lower()
                and (include_unconfirmed or r.confirmed_by_owner)]

    def freight_rates(self): return [f for f in self.freight if f.confirmed_by_owner]
    def recipe_for(self, product): return self.recipes.get(product)
    def settings(self): return self._settings
    def add_enquiry(self, e): self.enquiries[e.id] = e; return e.id
    def get_enquiry(self, eid): return self.enquiries.get(eid)
    def save_result(self, r): self.results[r.enquiry_id] = r
    def get_result(self, eid): return self.results.get(eid)
    def notes_for(self, party_id): return [n for n in self.notes if n.party_id == party_id]
    def add_note(self, note): self.notes.append(note)
    def save_run(self, run): self.runs[run.id] = run
    def add_step(self, step): self.steps.append(step)
    def add_approval(self, a): self.approvals[a.id] = a; return a.id
    def outbox_owner(self, text, run_id): self.owner_outbox.append(text)


def now() -> datetime:
    return datetime.now()
