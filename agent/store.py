"""The agent's view of the database. INTERFACE OWNER: Tarang (SqlStore in api/store_sql.py implements it too).

The agent, its tools and the API ONLY talk to storage through this protocol, so InMemoryStore (tests, evals, the
offline demo) and SqlStore (SQLite / PostgreSQL) are interchangeable. Both pass api/tests/test_store_contract.py.
Add a method here only after telling the team (it is a shared contract, docs/CONTRACTS.md section 3).

Rules every store keeps:
- ApprovalRequest.args and AgentStep.payload hold JSON values only (str, int, float, bool, None, list, dict):
  a Decimal goes in as a string. SqlStore refuses anything else with TypeError.
- The owner's number comes from configuration (OWNER_PHONE), never from stored data: save_settings keeps it.
- Approvals are insert-only (see add_approval) and every store returns copies of them.
- Other returned models: InMemoryStore returns its live objects, SqlStore returns copies. Change data through store
  methods only (save_raw_input, save_run, decide_rate, decide_approval, save_settings ...), never by changing a
  returned object and expecting the store to see it.
"""
from __future__ import annotations

import itertools
import re
import threading
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Literal, Optional, Protocol

from shared.models import (AgentRun, AgentStep, ApprovalRequest, ApprovalStatus, DeliveryStatus, Enquiry,
                           EnquiryResult, FreightRate, MemoryNote, Party, RawInput, Rate, Recipe, Settings)

DELIVERY_FIELDS = ("delivery_status", "delivery_message_id", "delivery_error", "delivery_updated_at")
_FINAL_FROM_SENDING = (DeliveryStatus.dry_run, DeliveryStatus.accepted, DeliveryStatus.failed, DeliveryStatus.unknown)


def delivery_move_allowed(approval_status, current, target) -> bool:
    """The one rule for record_delivery, shared by both stores. One-way:
    - sending | not_attempted | awaiting_manual_send: only the first record of an APPROVED approval;
    - refused: the first record of a REJECTED approval, or (manual mode) an approved one still awaiting_manual_send
      whose link re-check failed;
    - owner_confirmed_sent: only from awaiting_manual_send (the owner's own statement);
    - dry_run | accepted | failed | unknown: only from sending."""
    target = DeliveryStatus(target)
    current = DeliveryStatus(current) if current is not None else None
    approved = ApprovalStatus(approval_status) == ApprovalStatus.approved
    if target in (DeliveryStatus.sending, DeliveryStatus.not_attempted, DeliveryStatus.awaiting_manual_send):
        return current is None and approved
    if target == DeliveryStatus.refused:
        if current is None:
            return ApprovalStatus(approval_status) == ApprovalStatus.rejected
        return approved and current == DeliveryStatus.awaiting_manual_send
    if target == DeliveryStatus.owner_confirmed_sent:
        return approved and current == DeliveryStatus.awaiting_manual_send
    return target in _FINAL_FROM_SENDING and current == DeliveryStatus.sending

# Owner decision on a staged rate. Only an awaiting rate (neither flag) changes: "confirmed" / "rejected".
# The same decision again changes nothing ("already_*"); the opposite one is refused ("conflict").
RateDecision = Literal["confirmed", "rejected", "already_confirmed", "already_rejected", "conflict", "not_found"]

DECISIONS = (ApprovalStatus.approved, ApprovalStatus.rejected)  # the only states decide_approval moves to


def decision_target(status) -> ApprovalStatus:
    """approved or rejected (enum or its string); anything else is a ValueError."""
    target = ApprovalStatus(status)
    if target not in DECISIONS:
        raise ValueError(f"an approval can only be decided as approved or rejected, not {target.value}")
    return target


def status_value(status) -> str:
    return status.value if isinstance(status, ApprovalStatus) else str(status)


def check_rate_decision(rate) -> None:
    """Refuse a rate that is both confirmed and rejected (e.g. built with model_construct, skipping validation)."""
    if rate.confirmed_by_owner and rate.rejected_by_owner:
        raise ValueError("a rate cannot be both confirmed and rejected by the owner")


_MONTH = re.compile(r"\d{4}-(0[1-9]|1[0-2])")


def seed_price_history(rows: list[dict], source: str) -> list[dict]:
    """The seed's price_history rows as stored: material, month and value exactly as written (the value as a
    Decimal from its text), plus where they came from. A malformed row raises ValueError: never guessed."""
    out = []
    for h in rows:
        material, month = str(h.get("material", "")).strip(), str(h.get("month", ""))
        try:
            value = Decimal(str(h["avg_rate_per_kg"]))
        except (KeyError, InvalidOperation) as e:
            raise ValueError(f"price_history row {h!r} has no readable avg_rate_per_kg") from e
        if not material or not _MONTH.fullmatch(month) or not value.is_finite() or value <= 0:
            raise ValueError(f"price_history row {h!r} is not a material, a YYYY-MM month and a positive rate")
        out.append({"material": material, "month": month, "avg_rate_per_kg": value, "source": source})
    return out


class AgentStore(Protocol):
    # parties and inputs
    def get_party(self, party_id: str) -> Optional[Party]: ...
    def get_party_by_phone(self, phone: str) -> Optional[Party]: ...
    def list_parties(self) -> list[Party]: ...  # in the order they were stored (seed order)
    def get_raw_input(self, raw_id: str) -> Optional[RawInput]: ...
    # Insert, or replace the input with the same id in place (keeps its position): e.g. a voice transcript.
    def save_raw_input(self, raw: RawInput) -> None: ...
    def recent_messages(self, party_id: str, limit: int = 10) -> list[RawInput]: ...
    # rate book
    def add_rate(self, rate: Rate | FreightRate) -> str: ...
    # Default: confirmed only (what costing may use). include_unconfirmed adds awaiting rates; include_rejected
    # adds rejected ones (for the record). A rejected rate is never confirmed, so costing never sees it.
    def rates_for(self, material: str, include_unconfirmed: bool = False,
                  include_rejected: bool = False) -> list[Rate]: ...
    def freight_rates(self, include_unconfirmed: bool = False,
                      include_rejected: bool = False) -> list[FreightRate]: ...
    def get_rate(self, rate_id: str) -> Optional[Rate | FreightRate]: ...  # material or freight, any state
    # Atomic: check and change in one step. SqlStore: UPDATE ... SET confirmed_by_owner|rejected_by_owner = true
    # WHERE id = :id AND NOT confirmed_by_owner AND NOT rejected_by_owner; 1 row = won, 0 rows = re-read to classify.
    def decide_rate(self, rate_id: str, confirm: bool) -> RateDecision: ...
    # Guarded GST-treatment correction (owner only, via the API): sets gst_claimable on a MATERIAL rate
    # and returns the previous value; None when the id is unknown or names a freight rate. Never called
    # silently: historical stored values stay until the owner makes this explicit choice.
    def set_gst_claimable(self, rate_id: str, claimable: bool) -> Optional[bool]: ...
    def recipe_for(self, product: str) -> Optional[Recipe]: ...
    def list_recipes(self) -> list[Recipe]: ...
    def save_recipe(self, recipe: Recipe) -> None: ...  # upsert by product (hosted Settings editor; seed remains the default)
    def settings(self) -> Settings: ...  # owner_phone = the configured owner number (OWNER_PHONE)
    # Stores the business settings. Never changes the owner number: settings.owner_phone is ignored.
    def save_settings(self, settings: Settings) -> None: ...
    # T3.5 compare-and-set: only if the stored settings still equal `expected` (owner_phone not compared), store
    # `settings` and every result in `results` together, all or nothing. False = the settings changed meanwhile:
    # nothing was written. Only callers of this method are checked against each other; see docs/CONTRACTS.md.
    def save_settings_and_results(self, expected: Settings, settings: Settings,
                                  results: list[EnquiryResult]) -> bool: ...
    # Each material name that has a stored rate (any state), first spelling kept, sorted case-insensitively.
    def materials(self) -> list[str]: ...
    # Monthly average rates, oldest month first: [{"material", "month" ("YYYY-MM"), "avg_rate_per_kg" (Decimal),
    # "source" (where it came from, e.g. "seed:steel_brackets.json")}]. engine.cost.price_moves reads this shape.
    def price_history(self) -> list[dict]: ...
    # enquiries
    def add_enquiry(self, enquiry: Enquiry) -> str: ...
    def get_enquiry(self, enquiry_id: str) -> Optional[Enquiry]: ...
    # Newest first (created_at); equal times: the later stored first.
    def list_enquiries(self) -> list[Enquiry]: ...
    def save_result(self, result: EnquiryResult) -> None: ...
    def get_result(self, enquiry_id: str) -> Optional[EnquiryResult]: ...
    # memory
    def notes_for(self, party_id: str) -> list[MemoryNote]: ...
    def add_note(self, note: MemoryNote) -> None: ...
    # agent trace + approvals
    def save_run(self, run: AgentRun) -> None: ...  # insert, or replace the run with the same id
    def list_runs(self) -> list[AgentRun]: ...  # newest first (started_at); equal times in the order saved
    def add_step(self, step: AgentStep) -> None: ...
    def steps_for(self, run_id: str) -> list[AgentStep]: ...  # one run's steps in the order added
    # Insert-only: an id that is already stored (pending or decided) is a ValueError and the stored approval, decision
    # included, is unchanged. A revised message is a NEW approval with a new id. The store keeps its own copy: later
    # changes to the object passed in, or to any returned approval, never change the stored preview, recipient or args.
    def add_approval(self, a: ApprovalRequest) -> str: ...
    def get_approval(self, approval_id: str) -> Optional[ApprovalRequest]: ...  # a copy
    # Oldest first. status None = every approval; a status no approval has (or an unknown one) = [].
    def list_approvals(self, status: Optional[str] = None) -> list[ApprovalRequest]: ...
    # Atomic: pending -> approved | rejected, with decided_at, decided_by and owner_note, in one step.
    # Returns the stored, decided approval to the ONE caller that moved it; None if it does not exist or is no
    # longer pending (someone else decided: HTTP 409). Any other target status is a ValueError.
    # SqlStore: UPDATE approvals SET ... WHERE id = :id AND status = 'pending'; 1 row = won, committed first.
    def decide_approval(self, approval_id: str, status: ApprovalStatus, by: str,
                        note: Optional[str] = None) -> Optional[ApprovalRequest]: ...
    # T3.4 delivery record of an approval (kept apart from the approval: preview, recipient, args and decision never
    # change). Atomic and one-way (delivery_move_allowed): "sending" (the one send claim), "not_attempted" and
    # "awaiting_manual_send" only on an APPROVED approval with no record yet; "refused" on a REJECTED one with no
    # record, or from "awaiting_manual_send"; "owner_confirmed_sent" only from "awaiting_manual_send";
    # dry_run | accepted | failed | unknown only from "sending". True if this call made the change, else False.
    def record_delivery(self, approval_id: str, status: DeliveryStatus, message_id: Optional[str] = None,
                        error: Optional[str] = None) -> bool: ...
    def outbox_owner(self, text: str, run_id: str) -> None: ...  # message to the owner (no approval)
    def owner_messages(self, limit: int = 50) -> list[str]: ...  # the last `limit` owner messages, oldest first
    def new_id(self, prefix: str) -> str: ...


class InMemoryStore:
    """Good enough for tests, evals and the offline demo."""

    def __init__(self, parties=(), rates=(), freight=(), recipes=(), settings: Settings | None = None,
                 price_history=()):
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
        self._rate_lock = threading.Lock()  # decide_rate: one decision per rate, process-local
        self._approval_lock = threading.Lock()  # decide_approval: one decision per approval, process-local
        self._settings_lock = threading.Lock()  # save_settings / save_settings_and_results, process-local
        self.history: list[dict] = sorted((dict(h) for h in price_history), key=lambda h: h["month"])  # stable

    def new_id(self, prefix): return f"{prefix}_{next(self._ids)}"
    def get_party(self, party_id): return self.parties.get(party_id)
    def get_party_by_phone(self, phone): return next((p for p in self.parties.values() if p.phone == phone), None)
    def list_parties(self): return list(self.parties.values())
    def get_raw_input(self, raw_id): return self.raw.get(raw_id)
    def save_raw_input(self, raw): self.raw[raw.id] = raw  # a dict keeps the first position on replace
    def recent_messages(self, party_id, limit=10):
        return [r for r in self.raw.values() if r.party_id == party_id][-limit:]

    def add_rate(self, rate):
        check_rate_decision(rate)
        rate.id = rate.id or self.new_id("rate")
        (self.freight if isinstance(rate, FreightRate) else self.rates).append(rate)
        return rate.id

    @staticmethod
    def _listed(r, include_unconfirmed, include_rejected) -> bool:
        if r.rejected_by_owner:
            return include_rejected
        return r.confirmed_by_owner or include_unconfirmed

    def rates_for(self, material, include_unconfirmed=False, include_rejected=False):
        return [r for r in self.rates if r.material.lower() == material.lower()
                and self._listed(r, include_unconfirmed, include_rejected)]

    def freight_rates(self, include_unconfirmed=False, include_rejected=False):
        return [f for f in self.freight if self._listed(f, include_unconfirmed, include_rejected)]

    def get_rate(self, rate_id):
        return next((r for r in self.rates + self.freight if r.id == rate_id), None)

    def decide_rate(self, rate_id, confirm):
        with self._rate_lock:
            r = self.get_rate(rate_id)
            if r is None:
                return "not_found"
            if r.confirmed_by_owner:
                return "already_confirmed" if confirm else "conflict"
            if r.rejected_by_owner:
                return "conflict" if confirm else "already_rejected"
            if confirm:
                r.confirmed_by_owner = True
                return "confirmed"
            r.rejected_by_owner = True
            return "rejected"

    def set_gst_claimable(self, rate_id, claimable):
        r = next((x for x in self.rates if x.id == rate_id), None)
        if r is None:
            return None
        previous = r.gst_claimable
        r.gst_claimable = bool(claimable)
        return previous

    def recipe_for(self, product): return self.recipes.get(product)
    def list_recipes(self): return list(self.recipes.values())
    def save_recipe(self, recipe): self.recipes[recipe.product] = recipe
    def settings(self): return self._settings

    def save_settings(self, settings):
        # the owner number stays the configured one (set at construction from OWNER_PHONE)
        with self._settings_lock:
            self._settings = settings.model_copy(update={"owner_phone": self._settings.owner_phone})

    def save_settings_and_results(self, expected, settings, results):
        with self._settings_lock:
            if self._settings.model_copy(update={"owner_phone": ""}) != expected.model_copy(update={"owner_phone": ""}):
                return False
            for r in results:
                self.results[r.enquiry_id] = r
            self._settings = settings.model_copy(update={"owner_phone": self._settings.owner_phone})
            return True

    def materials(self):
        first: dict[str, str] = {}
        for r in self.rates:
            first.setdefault(r.material.lower(), r.material)
        return [first[k] for k in sorted(first)]

    def price_history(self):
        return [dict(h) for h in self.history]

    def add_enquiry(self, e): self.enquiries[e.id] = e; return e.id
    def get_enquiry(self, eid): return self.enquiries.get(eid)

    def list_enquiries(self):
        return sorted(reversed(list(self.enquiries.values())), key=lambda e: _aware_utc(e.created_at), reverse=True)
    def save_result(self, r): self.results[r.enquiry_id] = r
    def get_result(self, eid): return self.results.get(eid)
    def notes_for(self, party_id): return [n for n in self.notes if n.party_id == party_id]
    def add_note(self, note): self.notes.append(note)
    def save_run(self, run): self.runs[run.id] = run
    def list_runs(self): return sorted(self.runs.values(), key=lambda r: _aware_utc(r.started_at), reverse=True)  # stable
    def add_step(self, step): self.steps.append(step)
    def steps_for(self, run_id): return [st for st in self.steps if st.run_id == run_id]
    # Approvals are kept as private copies: the caller's object and every returned object are separate, so nothing
    # but decide_approval can change a stored approval (and it changes only the four decision fields).
    def add_approval(self, a):
        stored = a.model_copy(deep=True, update=dict.fromkeys(DELIVERY_FIELDS))  # delivery: only record_delivery
        with self._approval_lock:  # check and insert together: one creator per id
            if a.id in self.approvals:
                raise ValueError(f"approval {a.id} already exists; a revised message needs a new approval id")
            self.approvals[a.id] = stored
        return a.id

    def get_approval(self, approval_id):
        with self._approval_lock:
            a = self.approvals.get(approval_id)
            return a.model_copy(deep=True) if a is not None else None

    def list_approvals(self, status=None):
        want = None if status is None else status_value(status)
        with self._approval_lock:
            return [a.model_copy(deep=True) for a in self.approvals.values()
                    if want is None or a.status.value == want]

    def decide_approval(self, approval_id, status, by, note=None):
        target = decision_target(status)
        with self._approval_lock:  # check and change together; nothing slow happens under the lock
            a = self.approvals.get(approval_id)
            if a is None or a.status != ApprovalStatus.pending:
                return None
            a.status, a.decided_at, a.decided_by, a.owner_note = target, now(), by, note
            return a.model_copy(deep=True)

    def record_delivery(self, approval_id, status, message_id=None, error=None):
        status = DeliveryStatus(status)
        with self._approval_lock:  # check and change together; only the four delivery fields change
            a = self.approvals.get(approval_id)
            if a is None or not delivery_move_allowed(a.status, a.delivery_status, status):
                return False
            a.delivery_status, a.delivery_message_id, a.delivery_error = status, message_id, error
            a.delivery_updated_at = now()
            return True

    def outbox_owner(self, text, run_id): self.owner_outbox.append(text)
    def owner_messages(self, limit=50): return self.owner_outbox[-limit:] if limit > 0 else []


def now() -> datetime:
    return datetime.now()


def _aware_utc(value):
    """Sort-key normalization (mirrors api.control_plane.aware): naive stamps are UTC for COMPARISON ONLY."""
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
