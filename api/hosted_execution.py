"""Durable hosted agent execution and quota accounting (Batch 5.8). OWNER: Tarang.

The agent itself is unchanged (agent.loop.run_agent with the existing registry, guardrails and engine). This module is
the durable envelope around it for HOSTED workspaces:

  admit (HTTP, inside api.consequential.owner_fence)          -> agent_jobs row "queued" + quota reserved
  claim (worker)            -> "running", attempts+1, fencing_token+1, lease = now + lease_s
  run   (worker, no transaction held across any LLM call)
        every workspace WRITE of the run is fenced:   control txn [users, workspaces, agent_jobs FOR SHARE; membership
        read; token, running, unexpired lease, not cancelled, initiator still a member with OPERATE, workspace active]
        -> workspace txn -> COMMIT -> control txn ends.  The first write first commits effects_started = true.
  finish (worker)           -> terminal state + quota settled, only while the token still matches
  recover (any claimer)     -> an expired lease: settle the attempt CONSERVATIVELY (all reserved units counted used),
                               then requeue ONLY if the job never started effects (else "interrupted": never replayed)

Fencing. A worker whose lease expired, was taken over (token changed), was cancelled, or whose initiator/workspace lost
authority cannot commit a workspace write: the check refuses before anything is written, and a takeover or
revocation that starts during a write waits (FOR SHARE vs FOR UPDATE) until that write has committed. Finish and
release are token-checked, so a stale worker can never settle or overwrite another attempt.

Uncertain completion. The only external operation is the LLM call; it has no business side effect (the agent never
sends: any outbound action is an ApprovalRequest, decided by the owner in 5.7). A crash after a workspace write may
leave a partial run (its own consistent records): such a job is "interrupted" and surfaces to the owner; it is never
replayed, so no record is duplicated by a retry. No exactly-once claim is made about anything.

Quota (unit = one LLM call, chat or extract). Per UTC day: the global provider budget minus the configured reserve
(default 25%) and a per-workspace budget (business / trial). Admission reserves units_per_job in BOTH rows under row
locks (global first, then workspace); the table CHECK (reserved + used <= limit) is the hard limit. The metered LLM
refuses any call beyond the reservation. Settlement: used += units actually called, reserved -= the reservation.
Cancellation of a queued job releases its reservation. Recovery counts the whole reservation as used (the dead worker's
count is unknown). Missing, invalid or unavailable quota configuration or state: admission refused (fail closed).
No production quota value is built in: every budget comes from configuration (ExecutionPolicy.from_env).

Concurrency. Claims are serialised by a transaction-scoped advisory lock and bounded globally and per workspace;
queued jobs per workspace are bounded at admission. GET never executes or settles anything.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator, Optional

from sqlalchemy import and_, func, select, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from api import control_plane as cp
from api import workspace_context as wc
from api.consequential import ConsequentialRefused, Fence, _identity, bound_waits
from api.store_sql import SqlStore, require_engine_role

log = logging.getLogger(__name__)

CLAIM_LOCK_KEY = 0x55445953_5838  # transaction-scoped advisory lock serialising claims (released with the txn)
JOB_ID_RE = re.compile(r"job_[0-9a-f]{24}\Z")
IDEMPOTENCY_RE = re.compile(r"[A-Za-z0-9_-]{8,64}\Z")
TEXT_MAX = 4096  # matches the original assisted WhatsApp text-import bound
JOB_KINDS = ("owner_message", "inbound_message")


# ---------------------------------------------------------------- errors
class ExecutionError(RuntimeError):
    """Fixed messages; nothing about other workspaces, quotas of others or internals."""


class ExecutionUnavailable(ExecutionError):
    pass


class QuotaExhausted(ExecutionError):
    pass


class QueueFull(ExecutionError):
    pass


class IdempotencyConflict(ExecutionError):
    pass


class JobNotFound(ExecutionError):
    pass


class InvalidJob(ExecutionError):
    pass


class FenceRefused(ExecutionError):
    """A fenced write or lease operation was refused. reason: lease | cancelled | authority | unavailable."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"execution fenced: {reason}")


class ExecutionStopped(RuntimeError):
    """Raised by the metered LLM instead of a call (cancelled, lease lost, deadline, shutdown, unit cap)."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"agent execution stopped: {reason}")


# ---------------------------------------------------------------- policy
def _env_int(env, name: str, *, lo: int, hi: int, default: Optional[int] = None) -> int:
    raw = env.get(name)
    if raw is None or raw == "":
        if default is None:
            raise ExecutionUnavailable(f"{name} must be set when hosted agent execution is enabled")
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ExecutionUnavailable(f"{name} must be an integer") from None
    if not lo <= value <= hi:
        raise ExecutionUnavailable(f"{name} must be between {lo} and {hi}")
    return value


@dataclass(frozen=True)
class ExecutionPolicy:
    """Every budget and bound of hosted execution. Budgets have NO defaults (operator decisions); the mechanism
    parameters (lease, attempts, run deadline, reserve) have conservative defaults."""
    provider_budget_units: int  # global provider budget per UTC day, BEFORE the reserve is held back
    workspace_budget_units: int  # per business workspace per UTC day
    trial_budget_units: int  # per trial workspace per UTC day
    units_per_job: int  # reserved per attempt = the hard cap of LLM calls one attempt may make
    max_concurrent: int  # running jobs, all workspaces (this deployment)
    max_concurrent_per_workspace: int
    max_queued_per_workspace: int  # queued + running jobs one workspace may have
    reserve_percent: int = 25  # held back from admission (provider safety margin)
    lease_seconds: int = 60
    max_attempts: int = 2
    max_run_seconds: int = 300

    def __post_init__(self):
        for name in ("provider_budget_units", "workspace_budget_units", "trial_budget_units", "units_per_job",
                     "max_concurrent", "max_concurrent_per_workspace", "max_queued_per_workspace", "reserve_percent",
                     "lease_seconds", "max_attempts", "max_run_seconds"):
            v = getattr(self, name)
            if type(v) is not int or v < 0:
                raise ExecutionUnavailable(f"{name} must be a non-negative integer")
        if not 0 <= self.reserve_percent <= 90:
            raise ExecutionUnavailable("reserve_percent must be between 0 and 90")
        if min(self.units_per_job, self.max_concurrent, self.max_concurrent_per_workspace,
               self.max_queued_per_workspace, self.max_attempts) < 1 or self.lease_seconds < 5 \
                or self.max_run_seconds < 1:
            raise ExecutionUnavailable("execution bounds must be positive (lease at least 5 seconds)")
        if self.max_concurrent_per_workspace > self.max_concurrent:
            raise ExecutionUnavailable("the per-workspace concurrency cannot exceed the global concurrency")

    @property
    def global_limit(self) -> int:
        """Units admission may commit globally per day: the provider budget minus the reserve (rounded down)."""
        return self.provider_budget_units * (100 - self.reserve_percent) // 100

    def workspace_limit(self, kind: str) -> int:
        if kind == "business":
            return self.workspace_budget_units
        if kind == "trial":
            return self.trial_budget_units
        raise ExecutionUnavailable("unknown workspace kind")

    @classmethod
    def from_env(cls, env=None) -> Optional["ExecutionPolicy"]:
        """None unless AGENT_EXECUTION_ENABLED=1. Enabled: every budget must be set explicitly (fail closed)."""
        env = os.environ if env is None else env
        if env.get("AGENT_EXECUTION_ENABLED") != "1":
            return None
        big = 10 ** 9
        return cls(provider_budget_units=_env_int(env, "AGENT_PROVIDER_BUDGET_UNITS", lo=1, hi=big),
                   workspace_budget_units=_env_int(env, "AGENT_WORKSPACE_BUDGET_UNITS", lo=0, hi=big),
                   trial_budget_units=_env_int(env, "AGENT_TRIAL_BUDGET_UNITS", lo=0, hi=big),
                   units_per_job=_env_int(env, "AGENT_UNITS_PER_JOB", lo=1, hi=1000),
                   max_concurrent=_env_int(env, "AGENT_MAX_CONCURRENT", lo=1, hi=64),
                   max_concurrent_per_workspace=_env_int(env, "AGENT_MAX_CONCURRENT_PER_WORKSPACE", lo=1, hi=8),
                   max_queued_per_workspace=_env_int(env, "AGENT_MAX_QUEUED_PER_WORKSPACE", lo=1, hi=100),
                   reserve_percent=_env_int(env, "AGENT_PROVIDER_RESERVE_PERCENT", lo=0, hi=90, default=25),
                   lease_seconds=_env_int(env, "AGENT_LEASE_SECONDS", lo=5, hi=600, default=60),
                   max_attempts=_env_int(env, "AGENT_MAX_ATTEMPTS", lo=1, hi=5, default=2),
                   max_run_seconds=_env_int(env, "AGENT_MAX_RUN_SECONDS", lo=1, hi=3600, default=300))


# ---------------------------------------------------------------- records
@dataclass(frozen=True)
class Claim:
    """One claimed attempt. The fencing token is the attempt's identity: nothing of an older token commits."""
    job_id: str
    workspace_id: str
    initiated_by: str
    kind: str
    text: str
    token: int
    attempt: int
    reserved: int
    party_id: str | None = None
    channel: str | None = None
    enquiry: dict | None = None


_ID_LOCK = threading.Lock()
_last_id_us = 0


def new_job_id() -> str:
    """job_ + 13 hex digits of a strictly increasing microsecond stamp + 11 random hex digits. Claims order by
    (created_at, job_id); created_at can tie (same instant, or a coarse clock), so the id itself keeps admission
    order (FIFO) within this instance. The random part keeps ids unguessable across workspaces."""
    global _last_id_us
    with _ID_LOCK:
        _last_id_us = max(_last_id_us + 1, time.time_ns() // 1000)
        stamp = _last_id_us
    return f"job_{stamp:013x}{secrets.token_hex(6)[:11]}"


def _period(now: datetime) -> str:
    return now.astimezone(timezone.utc).date().isoformat()  # the UTC day


def _digest(kind: str, payload: dict) -> str:
    return hashlib.sha256(json.dumps({"kind": kind, "payload": payload}, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode("utf-8")).hexdigest()


def _share(q, conn):
    return q.with_for_update(read=True) if conn.dialect.name == "postgresql" else q


def _iso(value) -> Optional[str]:
    v = cp.aware(value)
    return v.isoformat() if v is not None else None


def job_view(row) -> dict:
    """The client view of a job (no payload, no lease owner, no token)."""
    return {"job_id": row.job_id, "kind": row.kind, "state": row.state, "attempts": int(row.attempts),
            "cancel_requested": bool(row.cancel_requested), "result_run_id": row.result_run_id, "error": row.error,
            "quota_used": int(row.quota_used), "created_at": _iso(row.created_at), "finished_at": _iso(row.finished_at)}


# ---------------------------------------------------------------- the repository (control engine)
class JobRepository:
    """Every durable execution and quota decision: one short control-plane transaction each, bounded waits."""

    def __init__(self, control: Engine, policy: ExecutionPolicy, *, clock=cp.utc_now):
        require_engine_role(control, cp.CONTROL_ENGINE)
        if not isinstance(policy, ExecutionPolicy):
            raise TypeError("JobRepository needs an ExecutionPolicy")
        self._engine, self.policy, self._clock = control, policy, clock

    @contextmanager
    def _tx(self) -> Iterator:
        with cp._transaction(self._engine) as conn:  # noqa: SLF001 - the control plane's checked transaction
            bound_waits(conn)
            yield conn

    # -- quota
    def _reserve(self, conn, workspace_id: str, kind: str, units: int, now: datetime) -> str:
        """Reserve `units` in the global and the workspace budget of today's period, or QuotaExhausted (nothing
        changed). Rows are locked global first, then workspace (one order everywhere)."""
        period = _period(now)
        limits = ((cp.GLOBAL_QUOTA_SCOPE, self.policy.global_limit),
                  (workspace_id, self.policy.workspace_limit(kind)))
        for scope, limit in limits:
            cp._upsert_absent(conn, cp.quota_budgets, dict(  # noqa: SLF001
                scope=scope, period=period, limit_units=limit, reserved_units=0, used_units=0, updated_at=now),
                ("scope", "period"))
        rows = {}
        for scope, _limit in limits:
            rows[scope] = conn.execute(select(cp.quota_budgets).where(and_(
                cp.quota_budgets.c.scope == scope, cp.quota_budgets.c.period == period)).with_for_update()).one()
        for scope, limit in limits:
            r = rows[scope]
            if int(r.reserved_units) + int(r.used_units) + units > limit:
                raise QuotaExhausted("the agent's usage budget is exhausted for today")
        for scope, limit in limits:
            conn.execute(update(cp.quota_budgets).where(and_(
                cp.quota_budgets.c.scope == scope, cp.quota_budgets.c.period == period)).values(
                limit_units=limit, reserved_units=cp.quota_budgets.c.reserved_units + units, updated_at=now))
        return period

    def _settle(self, conn, workspace_id: str, period: str, reserved: int, used: int, now: datetime) -> None:
        if reserved <= 0:
            return
        used = max(0, min(used, reserved))
        for scope in (cp.GLOBAL_QUOTA_SCOPE, workspace_id):
            n = conn.execute(update(cp.quota_budgets).where(and_(
                cp.quota_budgets.c.scope == scope, cp.quota_budgets.c.period == period,
                cp.quota_budgets.c.reserved_units >= reserved)).values(
                reserved_units=cp.quota_budgets.c.reserved_units - reserved,
                used_units=cp.quota_budgets.c.used_units + used, updated_at=now)).rowcount
            if n != 1:
                raise ExecutionUnavailable("quota state is inconsistent")  # fail closed: the whole txn rolls back

    def budget(self, scope: str, period: str) -> Optional[dict]:
        with self._tx() as conn:
            r = conn.execute(select(cp.quota_budgets).where(and_(
                cp.quota_budgets.c.scope == scope, cp.quota_budgets.c.period == period))).first()
        return None if r is None else {"limit": int(r.limit_units), "reserved": int(r.reserved_units),
                                       "used": int(r.used_units)}

    # -- admission
    def admit(self, *, workspace_id: str, workspace_kind: str, user_id: str, idempotency_key: str,
              text_: str, conn=None, party_id: str | None = None, channel: str | None = None,
              enquiry: dict | None = None) -> tuple[dict, bool]:
        """(job view, created). A repeat of the same key with the same request returns the same job (created=False);
        the same key with a different request is refused. Quota is reserved in the same transaction.
        conn: an open CONTROL transaction to admit in (the authorization fence's own: then the authority check, the
        job and its reservation are ONE transaction, committed by the caller). Otherwise its own transaction."""
        if not isinstance(idempotency_key, str) or not IDEMPOTENCY_RE.fullmatch(idempotency_key):
            raise InvalidJob("idempotency key invalid")
        if not isinstance(text_, str) or not text_.strip() or len(text_) > TEXT_MAX:
            raise InvalidJob("message invalid")
        if enquiry is not None:
            if party_id is not None or channel is not None or not isinstance(enquiry, dict) or not enquiry:
                raise InvalidJob("enquiry job invalid")
            kind, payload = "enquiry_created", {"text": text_, "enquiry": enquiry}
        elif party_id is None:
            if channel is not None:
                raise InvalidJob("message sender invalid")
            kind, payload = "owner_message", {"text": text_}
        else:
            if not isinstance(party_id, str) or not party_id or len(party_id) > 100 \
                    or channel not in ("manual_text", "manual_voice"):
                raise InvalidJob("message sender invalid")
            kind, payload = "inbound_message", {"text": text_, "party_id": party_id, "channel": channel}
        digest = _digest(kind, payload)
        if conn is not None:
            try:
                with conn.begin_nested():  # a lost idempotency race rolls back to here; the fence stays usable
                    return self._admit_in(conn, workspace_id, workspace_kind, user_id, idempotency_key, kind,
                                          payload, digest)
            except SQLAlchemyError as e:
                if "uq_agent_jobs_idempotency" not in str(getattr(e, "orig", e)):
                    raise ExecutionUnavailable("agent execution is temporarily unavailable") from None
                return self._repeat(conn, workspace_id, idempotency_key, digest)
        try:
            with self._tx() as own:
                return self._admit_in(own, workspace_id, workspace_kind, user_id, idempotency_key, kind, payload,
                                      digest)
        except SQLAlchemyError as e:
            if "uq_agent_jobs_idempotency" in str(getattr(e, "orig", e)):  # a concurrent identical admission won
                with self._tx() as own:
                    return self._repeat(own, workspace_id, idempotency_key, digest)
            raise ExecutionUnavailable("agent execution is temporarily unavailable") from None

    @staticmethod
    def _repeat(conn, workspace_id: str, idempotency_key: str, digest: str) -> tuple[dict, bool]:
        row = conn.execute(select(cp.agent_jobs).where(and_(
            cp.agent_jobs.c.workspace_id == workspace_id, cp.agent_jobs.c.idempotency_key == idempotency_key))).first()
        if row is not None and row.request_digest == digest:
            return job_view(row), False
        raise IdempotencyConflict("that idempotency key was used for a different request")

    def _admit_in(self, conn, workspace_id, workspace_kind, user_id, idempotency_key, kind, payload,
                  digest) -> tuple[dict, bool]:
        now = self._clock()
        existing = conn.execute(select(cp.agent_jobs).where(and_(
            cp.agent_jobs.c.workspace_id == workspace_id,
            cp.agent_jobs.c.idempotency_key == idempotency_key))).first()
        if existing is not None:
            if existing.request_digest != digest:
                raise IdempotencyConflict("that idempotency key was used for a different request")
            return job_view(existing), False
        open_jobs = conn.execute(select(func.count()).select_from(cp.agent_jobs).where(and_(
            cp.agent_jobs.c.workspace_id == workspace_id,
            cp.agent_jobs.c.state.in_(("queued", "running"))))).scalar_one()
        if open_jobs >= self.policy.max_queued_per_workspace:
            raise QueueFull("too many agent requests are waiting; try again later")
        units = self.policy.units_per_job
        period = self._reserve(conn, workspace_id, workspace_kind, units, now)
        job_id = new_job_id()
        conn.execute(cp.agent_jobs.insert().values(
            job_id=job_id, workspace_id=workspace_id, initiated_by=user_id, idempotency_key=idempotency_key,
            request_digest=digest, kind=kind, payload=json.dumps(payload, ensure_ascii=False), state="queued",
            attempts=0, max_attempts=self.policy.max_attempts, fencing_token=0, lease_owner=None,
            lease_expires_at=None, cancel_requested=False, effects_started=False, quota_period=period,
            quota_reserved=units, quota_used=0, result_run_id=None, error=None, created_at=now,
            updated_at=now, finished_at=None))
        row = conn.execute(select(cp.agent_jobs).where(cp.agent_jobs.c.job_id == job_id)).one()
        return job_view(row), True

    def get(self, workspace_id: str, job_id: str) -> dict:
        """Pure read (GET): never executes, claims, recovers or settles anything."""
        if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
            raise JobNotFound("job not found")
        with self._tx() as conn:
            row = conn.execute(select(cp.agent_jobs).where(and_(
                cp.agent_jobs.c.job_id == job_id, cp.agent_jobs.c.workspace_id == workspace_id))).first()
        if row is None:
            raise JobNotFound("job not found")
        return job_view(row)

    def cancel(self, workspace_id: str, job_id: str, conn=None) -> dict:
        """queued -> cancelled (reservation released); running -> cancel_requested (the worker stops before its next
        LLM call and every further write is fenced off); terminal -> unchanged (idempotent). conn: as in admit."""
        if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
            raise JobNotFound("job not found")
        with (nullcontext(conn) if conn is not None else self._tx()) as conn:
            row = conn.execute(select(cp.agent_jobs).where(and_(
                cp.agent_jobs.c.job_id == job_id, cp.agent_jobs.c.workspace_id == workspace_id))
                .with_for_update()).first()
            if row is None:
                raise JobNotFound("job not found")
            now = self._clock()
            if row.state == "queued":
                self._settle(conn, row.workspace_id, row.quota_period, int(row.quota_reserved), 0, now)
                conn.execute(update(cp.agent_jobs).where(cp.agent_jobs.c.job_id == job_id).values(
                    state="cancelled", cancel_requested=True, quota_reserved=0, finished_at=now, updated_at=now,
                    error="cancelled"))
            elif row.state == "running" and not row.cancel_requested:
                conn.execute(update(cp.agent_jobs).where(cp.agent_jobs.c.job_id == job_id).values(
                    cancel_requested=True, updated_at=now))
            row = conn.execute(select(cp.agent_jobs).where(cp.agent_jobs.c.job_id == job_id)).one()
            return job_view(row)

    # -- claims, leases and fencing
    def claim(self, worker_id: str) -> Optional[Claim]:
        """Recover expired leases, then claim the oldest eligible queued job within the concurrency bounds."""
        with self._tx() as conn:
            if conn.dialect.name == "postgresql":
                conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": CLAIM_LOCK_KEY})
            now = self._clock()
            self._recover_expired(conn, now)
            running = dict(conn.execute(select(cp.agent_jobs.c.workspace_id, func.count())
                                        .where(cp.agent_jobs.c.state == "running")
                                        .group_by(cp.agent_jobs.c.workspace_id)).all())
            if sum(running.values()) >= self.policy.max_concurrent:
                return None
            q = (select(cp.agent_jobs.c.job_id, cp.agent_jobs.c.workspace_id)
                 .select_from(cp.agent_jobs.join(cp.workspaces,
                                                 cp.workspaces.c.workspace_id == cp.agent_jobs.c.workspace_id))
                 .where(and_(cp.agent_jobs.c.state == "queued", cp.workspaces.c.state == cp.ACTIVE))
                 .order_by(cp.agent_jobs.c.created_at, cp.agent_jobs.c.job_id).limit(64))
            if conn.dialect.name == "postgresql":
                q = q.with_for_update(skip_locked=True, of=cp.agent_jobs)
            for job_id, ws in conn.execute(q).all():
                if running.get(ws, 0) >= self.policy.max_concurrent_per_workspace:
                    continue
                conn.execute(update(cp.agent_jobs).where(cp.agent_jobs.c.job_id == job_id).values(
                    state="running", attempts=cp.agent_jobs.c.attempts + 1,
                    fencing_token=cp.agent_jobs.c.fencing_token + 1, lease_owner=worker_id[:64],
                    lease_expires_at=now + timedelta(seconds=self.policy.lease_seconds), updated_at=now))
                r = conn.execute(select(cp.agent_jobs).where(cp.agent_jobs.c.job_id == job_id)).one()
                payload = json.loads(r.payload)
                return Claim(r.job_id, r.workspace_id, r.initiated_by, r.kind, payload["text"],
                             int(r.fencing_token), int(r.attempts), int(r.quota_reserved),
                             payload.get("party_id"), payload.get("channel"), payload.get("enquiry"))
            return None

    def _recover_expired(self, conn, now: datetime) -> int:
        q = (select(cp.agent_jobs, cp.workspaces.c.kind.label("ws_kind"))
             .select_from(cp.agent_jobs.join(cp.workspaces,
                                             cp.workspaces.c.workspace_id == cp.agent_jobs.c.workspace_id))
             .where(and_(cp.agent_jobs.c.state == "running", cp.agent_jobs.c.lease_expires_at <= now)))
        if conn.dialect.name == "postgresql":
            q = q.with_for_update(skip_locked=True, of=cp.agent_jobs)  # a share-locked (writing) job is skipped
        rows = conn.execute(q).all()
        for r in rows:
            log.warning("agent job %s: lease expired; recovering conservatively", r.job_id)
            self._end_attempt(conn, r, r.ws_kind, now, units=int(r.quota_reserved), reason="lease_expired")
        return len(rows)

    def _end_attempt(self, conn, row, ws_kind: str, now: datetime, *, units: int, reason: str) -> str:
        """Settle this attempt, then decide: cancelled / interrupted (effects started: never replayed) / failed
        (attempts exhausted or no quota for a retry) / queued again (nothing was written: safe to retry)."""
        reserved = int(row.quota_reserved)
        self._settle(conn, row.workspace_id, row.quota_period, reserved, units, now)
        values = dict(lease_owner=None, lease_expires_at=None, updated_at=now, quota_reserved=0,
                      quota_used=cp.agent_jobs.c.quota_used + max(0, min(units, reserved)))
        if row.cancel_requested:
            values.update(state="cancelled", error="cancelled", finished_at=now)
        elif row.effects_started:
            values.update(state="interrupted", error=f"interrupted:{reason}"[:64], finished_at=now)
        elif int(row.attempts) >= int(row.max_attempts):
            values.update(state="failed", error=f"attempts_exhausted:{reason}"[:64], finished_at=now)
        else:
            try:
                period = self._reserve(conn, row.workspace_id, ws_kind, self.policy.units_per_job, now)
                values.update(state="queued", quota_reserved=self.policy.units_per_job, quota_period=period,
                              error=f"retry:{reason}"[:64])
            except QuotaExhausted:
                values.update(state="failed", error="quota_exhausted", finished_at=now)
        conn.execute(update(cp.agent_jobs).where(cp.agent_jobs.c.job_id == row.job_id).values(**values))
        return values["state"]

    def renew(self, claim: Claim) -> tuple[bool, bool]:
        """(still mine, cancel requested). Extends the lease only while the token matches and it has not expired."""
        with self._tx() as conn:
            now = self._clock()
            n = conn.execute(update(cp.agent_jobs).where(and_(
                cp.agent_jobs.c.job_id == claim.job_id, cp.agent_jobs.c.fencing_token == claim.token,
                cp.agent_jobs.c.state == "running", cp.agent_jobs.c.lease_expires_at > now)).values(
                lease_expires_at=now + timedelta(seconds=self.policy.lease_seconds), updated_at=now)).rowcount
            cancel = conn.execute(select(cp.agent_jobs.c.cancel_requested)
                                  .where(cp.agent_jobs.c.job_id == claim.job_id)).scalar()
            return n == 1, bool(cancel)

    def mark_effects(self, claim: Claim) -> None:
        """Commit effects_started BEFORE the first workspace write (conservative: a crash in between makes the job
        "interrupted", never replayed)."""
        with self._tx() as conn:
            now = self._clock()
            n = conn.execute(update(cp.agent_jobs).where(and_(
                cp.agent_jobs.c.job_id == claim.job_id, cp.agent_jobs.c.fencing_token == claim.token,
                cp.agent_jobs.c.state == "running", cp.agent_jobs.c.lease_expires_at > now,
                cp.agent_jobs.c.cancel_requested.is_(False))).values(effects_started=True, updated_at=now)).rowcount
            if n != 1:
                raise FenceRefused(self._why(conn, claim, now))

    def _why(self, conn, claim: Claim, now: datetime) -> str:
        r = conn.execute(select(cp.agent_jobs.c.fencing_token, cp.agent_jobs.c.state, cp.agent_jobs.c.cancel_requested,
                                cp.agent_jobs.c.lease_expires_at).where(cp.agent_jobs.c.job_id == claim.job_id)).first()
        if r is None or int(r.fencing_token) != claim.token or r.state != "running" \
                or cp.aware(r.lease_expires_at) <= now:
            return "lease"
        return "cancelled" if r.cancel_requested else "authority"

    @contextmanager
    def fence(self, claim: Claim) -> Iterator[None]:
        """Hold the job's authority locked across ONE workspace write (see the module docstring)."""
        try:
            with self._tx() as conn:
                u = conn.execute(_share(select(cp.users.c.status).where(cp.users.c.user_id == claim.initiated_by),
                                        conn)).first()
                w = conn.execute(_share(select(cp.workspaces.c.state, cp.workspaces.c.schema_version)
                                        .where(cp.workspaces.c.workspace_id == claim.workspace_id), conn)).first()
                j = conn.execute(_share(select(cp.agent_jobs.c.fencing_token, cp.agent_jobs.c.state,
                                               cp.agent_jobs.c.lease_expires_at, cp.agent_jobs.c.cancel_requested)
                                        .where(cp.agent_jobs.c.job_id == claim.job_id), conn)).first()
                m = conn.execute(select(cp.memberships.c.role).where(and_(
                    cp.memberships.c.user_id == claim.initiated_by,
                    cp.memberships.c.workspace_id == claim.workspace_id))).first()
                now = self._clock()
                if j is None or int(j.fencing_token) != claim.token or j.state != "running" \
                        or cp.aware(j.lease_expires_at) <= now:
                    raise FenceRefused("lease")
                if j.cancel_requested:
                    raise FenceRefused("cancelled")
                if (u is None or u.status != "active" or w is None or w.state != cp.ACTIVE
                        or w.schema_version != cp.WORKSPACE_SCHEMA_VERSION or m is None
                        or wc.OPERATE not in wc.ROLE_CAPABILITIES.get(m.role, frozenset())):
                    raise FenceRefused("authority")
                yield Fence(conn, _identity(conn))
        except FenceRefused:
            raise
        except SQLAlchemyError:
            raise FenceRefused("unavailable") from None

    def finish(self, claim: Claim, *, state: str, units: int, run_id: Optional[str] = None,
               error: Optional[str] = None) -> bool:
        """Terminal outcome of THIS attempt, quota settled with the units actually called. False (nothing changed)
        when the attempt is no longer the job's current one (taken over, recovered)."""
        if state not in ("succeeded", "failed", "cancelled"):
            raise ValueError("unknown terminal state")
        with self._tx() as conn:
            row = conn.execute(select(cp.agent_jobs).where(cp.agent_jobs.c.job_id == claim.job_id)
                               .with_for_update()).first()
            if row is None or row.state != "running" or int(row.fencing_token) != claim.token:
                return False
            now = self._clock()
            reserved = int(row.quota_reserved)
            self._settle(conn, row.workspace_id, row.quota_period, reserved, units, now)
            conn.execute(update(cp.agent_jobs).where(cp.agent_jobs.c.job_id == claim.job_id).values(
                state=state, quota_reserved=0, quota_used=cp.agent_jobs.c.quota_used + max(0, min(units, reserved)),
                lease_owner=None, lease_expires_at=None, result_run_id=(run_id or None) and str(run_id)[:64],
                error=(error or None) and str(error)[:64], finished_at=now, updated_at=now))
            return True

    def release(self, claim: Claim, *, units: int, reason: str) -> Optional[str]:
        """End THIS attempt without a terminal outcome of its own (shutdown, setup failure): see _end_attempt.
        None when the attempt is no longer current."""
        with self._tx() as conn:
            row = conn.execute(select(cp.agent_jobs, cp.workspaces.c.kind.label("ws_kind"))
                               .select_from(cp.agent_jobs.join(
                                   cp.workspaces, cp.workspaces.c.workspace_id == cp.agent_jobs.c.workspace_id))
                               .where(cp.agent_jobs.c.job_id == claim.job_id)
                               .with_for_update(of=cp.agent_jobs)).first()
            if row is None or row.state != "running" or int(row.fencing_token) != claim.token:
                return None
            return self._end_attempt(conn, row, row.ws_kind, self._clock(), units=units, reason=reason)


# ---------------------------------------------------------------- the worker side
class _Lease:
    """A worker's view of its claim: local stop flags plus the fenced write protocol."""

    def __init__(self, repo: JobRepository, claim: Claim):
        self.repo, self.claim = repo, claim
        self.lost = False
        self.cancelled = False
        self.effects = False
        self._lock = threading.Lock()

    def before_write(self) -> None:
        with self._lock:
            if self.effects:
                return
        try:
            self.repo.mark_effects(self.claim)
        except FenceRefused as e:
            self._note(e.reason)
            raise
        with self._lock:
            self.effects = True

    @contextmanager
    def fence(self) -> Iterator[Fence]:
        try:
            with self.repo.fence(self.claim) as f:
                yield f
        except FenceRefused as e:
            self._note(e.reason)
            raise

    def _note(self, reason: str) -> None:
        if reason in ("lease", "unconfirmed"):  # unconfirmed: this attempt's authority can no longer be shown
            self.lost = True
        elif reason == "cancelled":
            self.cancelled = True


class FencedStore(SqlStore):
    """The workspace SqlStore of one claimed attempt: reads unchanged; EVERY write transaction is preceded by the
    committed effects marker and runs inside the job's fence (no write of a stale, cancelled or de-authorised attempt
    can commit)."""

    @classmethod
    def wrap(cls, store: SqlStore, lease: _Lease) -> "FencedStore":
        if not isinstance(store, SqlStore) or store.workspace is None:
            raise TypeError("FencedStore wraps a workspace SqlStore")
        fenced = cls.__new__(cls)
        fenced.__dict__.update(store.__dict__)
        fenced._lease = lease
        return fenced

    @contextmanager
    def _write(self, isolation_level=None):
        """Every agent write. The effects marker is committed first (a crash after it makes the job "interrupted",
        never replayed). PostgreSQL: the FIRST statement of the workspace transaction is udyog_authz.job_write, which
        locks the initiator, job and workspace rows for the rest of THIS transaction and checks token, lease,
        cancellation, membership and workspace state: one transaction, so a replacement worker (or a cancellation,
        recovery, revocation) cannot act between the check and the commit; a stale attempt is refused before it writes.
        Other dialects (offline tests only): the verified two-transaction fence."""
        self._lease.before_write()
        if self.engine.dialect.name != "postgresql":
            with self._fenced_two_transactions() as c:
                yield c
            return
        from api import authorization_sql as az
        claim = self._lease.claim
        try:
            az.ensure_ready(self.engine)
        except (az.AuthorizationUnavailable, SQLAlchemyError):
            log.error("agent job %s: writes refused: atomic authorization is not installed as required", claim.job_id)
            self._lease._note("unavailable")  # noqa: SLF001
            raise FenceRefused("unavailable") from None
        try:
            with SqlStore._write(self, isolation_level) as c:
                bound_waits(c)
                verdict = az.job_write(c, job_id=claim.job_id, token=claim.token, user_id=claim.initiated_by,
                                       workspace_id=claim.workspace_id, schema_name=self.workspace.name,
                                       capability=wc.OPERATE, now=self._lease.repo._clock())  # noqa: SLF001
                if verdict != "ok":
                    reason = verdict if verdict in ("lease", "cancelled", "authority") else "unavailable"
                    self._lease._note(reason)  # noqa: SLF001
                    raise FenceRefused(reason)
                yield c
        except SQLAlchemyError:
            self._lease._note("unavailable")  # noqa: SLF001
            raise FenceRefused("unavailable") from None

    @contextmanager
    def _fenced_two_transactions(self):
        """Offline (SQLite) only: the verified two-transaction fence (pre- and post-commit checks)."""
        with self._lease.fence() as fence:
            with SqlStore._write(self) as c:
                yield c
                try:
                    fence.held()
                except ConsequentialRefused:
                    self._lease._note("unavailable")  # noqa: SLF001
                    raise FenceRefused("unavailable") from None
            try:
                fence.held()
            except ConsequentialRefused:
                log.error("agent job %s: a write committed but its fence could not be confirmed",
                          self._lease.claim.job_id)
                self._lease._note("unconfirmed")  # noqa: SLF001
                raise FenceRefused("unconfirmed") from None


class MeteredLLM:
    """The provider abstraction, metered: each chat/extract call is admitted against the attempt's reservation and
    stop conditions BEFORE it is made (a call that was started is counted, whatever its outcome)."""

    def __init__(self, inner, cap: int, should_stop: Callable[[], Optional[str]]):
        self._inner, self._cap, self._should_stop = inner, int(cap), should_stop
        self.calls = 0
        self.stop_reason: Optional[str] = None
        self._lock = threading.Lock()

    def _admit(self) -> None:
        reason = self._should_stop()
        with self._lock:
            if reason is None and self.calls >= self._cap:
                reason = "unit_cap"
            if reason is not None:
                self.stop_reason = self.stop_reason or reason
                raise ExecutionStopped(reason)
            self.calls += 1

    def chat(self, *args, **kwargs):
        self._admit()
        return self._inner.chat(*args, **kwargs)

    def extract(self, *args, **kwargs):
        self._admit()
        return self._inner.extract(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


# FAIL CLOSED: reviewed local tools use the workspace store, engine or metered LLM. The optional HRC-STEEL market
# tool uses the hosted benchmark cache and refresh cap. A tool registered later remains refused in hosted execution;
# the shared registry and local mode are unchanged.
HOSTED_ALLOWED_TOOLS = frozenset({
    "extract_quote", "extract_enquiry",                      # LLM extraction via ctx.llm (metered)
    "stage_rate", "lookup_rates", "get_party_profile", "remember_note", "create_enquiry",  # workspace store
    "cost_enquiry", "price_check",                           # engine/ maths on the store
    "notify_owner",                                          # owner outbox only
    "draft_quote", "request_rates",                          # ApprovalRequest only: never sends
})
# Market is available only with its credential and separate refresh cap. Direct WhatsApp-media transcription remains
# unavailable to hosted jobs; owners upload and review audio before importing its transcript.
HOSTED_UNAVAILABLE_TOOLS = {
    "market_price": "the live market benchmark is not configured. Costing never depends on it.",
    "transcribe_voice": "voice notes cannot be transcribed in the hosted service yet; ask the owner to type the "
                        "message.",
}
_UNREVIEWED = "this tool is not available in the hosted service."


class HostedToolRegistry:
    """The execution boundary for hosted jobs: wraps the shared registry (never modifies it). Only HOSTED_ALLOWED_TOOLS
    are offered to the model (claude_tools) or run (run); anything else, unavailable or simply unreviewed, is refused
    BEFORE validation or any handler code. The allowlist is the module constant: it cannot be widened per instance."""

    def __init__(self, base):
        self._base = base
        self._market_enabled = bool(os.getenv("COMMODITY_PRICE_API_KEY"))
        self._allowed = HOSTED_ALLOWED_TOOLS | ({"market_price"} if self._market_enabled else set())
        self.specs = {n: s for n, s in base.specs.items() if n in self._allowed}

    def claude_tools(self, names):
        return self._base.claude_tools([n for n in names if n in self._allowed])

    def run(self, name, raw_input, ctx, prepare=None):
        from shared.models import ToolResult
        if name not in self._allowed:
            log.info("hosted job: tool refused (not admitted in hosted execution)")
            return ToolResult(ok=False, error="tool unavailable: " + HOSTED_UNAVAILABLE_TOOLS.get(name, _UNREVIEWED))
        if name == "market_price":
            # Share the frontend's one-hour cache and global refresh cap; never run an unmetered arbitrary symbol.
            try:
                args = self._base.specs[name].input_model.model_validate(raw_input)
                if prepare is not None:
                    args = prepare(name, args, ctx)
                    if isinstance(args, ToolResult):
                        return args
                if args.symbol not in (None, "HRC-STEEL"):
                    return ToolResult(ok=False, error="hosted market lookup supports HRC-STEEL only")
                from api.hosted_provider_routes import _market_benchmark
                return ToolResult(ok=True, data=_market_benchmark())
            except Exception as exc:
                log.warning("hosted market tool unavailable (%s)", type(exc).__name__)
                return ToolResult(ok=False, error="market benchmark is temporarily unavailable")
        return self._base.run(name, raw_input, ctx, prepare)


def _default_registry():
    from api.deps import get_registry
    return get_registry()


def hosted_registry(registry) -> HostedToolRegistry:
    return registry if isinstance(registry, HostedToolRegistry) else HostedToolRegistry(registry)


class HostedExecution:
    """Workers that claim and run jobs. Tracked threads; request_stop() stops new claims and makes running attempts
    stop before their next LLM call; shutdown() waits (bounded) for every worker thread to end. When `runtime` is
    given, every claim and run is counted as a runtime operation, so HostedRuntime.close() never disposes the engines
    under a running worker (it requests the stop first, then drains)."""

    def __init__(self, repo: JobRepository, *, directory, stores, llm_factory: Callable[[], object],
                 registry_factory: Callable[[], object] = _default_registry, runtime=None,
                 worker_id: Optional[str] = None, poll_seconds: float = 1.0, clock=cp.utc_now):
        if not callable(llm_factory):
            raise TypeError("HostedExecution needs an llm_factory")
        self.repo, self._directory, self._stores = repo, directory, stores
        self._llm_factory, self._registry_factory, self._runtime = llm_factory, registry_factory, runtime
        self.worker_id = worker_id or f"w_{secrets.token_hex(6)}"
        self._poll, self._clock = poll_seconds, clock
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def attach(self, runtime) -> None:
        self._runtime = runtime

    def start(self, threads: int) -> None:
        if not 1 <= int(threads) <= self.repo.policy.max_concurrent:
            raise ValueError("worker threads must be between 1 and max_concurrent")
        with self._lock:
            if self._stop.is_set():
                raise ExecutionUnavailable("execution is stopping")
            for i in range(int(threads)):
                t = threading.Thread(target=self._loop, name=f"udyog-agent-{self.worker_id}-{i}", daemon=True)
                self._threads.append(t)
                t.start()

    def alive(self) -> int:
        with self._lock:
            return sum(t.is_alive() for t in self._threads)

    def request_stop(self) -> None:
        self._stop.set()

    def shutdown(self, timeout: float) -> bool:
        """Stop and wait (one monotonic deadline) for every worker thread. True = all ended."""
        self.request_stop()
        deadline = time.monotonic() + max(0.0, timeout)
        with self._lock:
            threads = list(self._threads)
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))
        return not any(t.is_alive() for t in threads)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                worked = self.run_once()
            except wc.HostedModeUnavailable:
                return  # the runtime is closing: no new work
            except Exception as e:  # noqa: BLE001 - a worker never dies on one job; type only
                log.error("agent worker error (%s)", type(e).__name__)
                worked = None
            if worked is None:
                self._stop.wait(self._poll)

    def run_once(self) -> Optional[str]:
        """Claim at most one job and run it to an outcome. Returns the outcome, or None when nothing was claimed."""
        if self._stop.is_set():
            return None
        with (self._runtime.operation() if self._runtime is not None else nullcontext()):
            claim = self.repo.claim(self.worker_id)
            if claim is None:
                return None
            return self._execute(claim)

    def _execute(self, claim: Claim) -> str:
        from agent.business_identity import BusinessIdentity, BusinessIdentityUnavailable, run_with_business_identity
        from agent.loop import run_agent
        from shared.models import AgentEvent, EventKind, RawInput, Channel, PartyType
        lease = _Lease(self.repo, claim)
        deadline = time.monotonic() + self.repo.policy.max_run_seconds
        beat_stop = threading.Event()

        def heartbeat():
            interval = max(1.0, self.repo.policy.lease_seconds / 3)
            while not beat_stop.wait(interval):
                try:
                    mine, cancel = self.repo.renew(claim)
                except Exception:  # noqa: BLE001 - an unrenewed lease expires on its own: fail safe
                    continue
                if not mine:
                    lease.lost = True
                    return
                if cancel:
                    lease.cancelled = True

        def should_stop() -> Optional[str]:
            if lease.lost:
                return "lease"
            if lease.cancelled:
                return "cancelled"
            if self._stop.is_set():
                return "shutdown"
            if time.monotonic() >= deadline:
                return "deadline"
            return None

        hb = threading.Thread(target=heartbeat, name=f"udyog-lease-{claim.job_id}", daemon=True)
        hb.start()
        llm = None
        try:
            record = self._directory.lookup(claim.workspace_id)
            if record is None or record.state != cp.ACTIVE:
                return self.repo.release(claim, units=0, reason="workspace_unavailable") or "lost"
            store = FencedStore.wrap(self._stores.store_for(record), lease)
            identity = BusinessIdentity(record.schema.name, record.config.unit_name,
                                        store.settings().workshop_city)
            # Refuse before ANY write (RawInput/enquiry rows below are fenced writes): same usability rule
            # run_with_business_identity applies, checked up front so a nameless workspace fails with no effects.
            from agent import business_identity as _bi
            if _bi._checked(identity.unit_name)[1] or not _bi._workspace_ok(identity.workspace):
                raise BusinessIdentityUnavailable("this workspace has no usable business name; the run was not started")
            llm = MeteredLLM(self._llm_factory(), claim.reserved, should_stop)
            if claim.kind == "inbound_message":
                party = store.get_party(claim.party_id)
                if party is None or party.type not in (PartyType.supplier, PartyType.transporter, PartyType.buyer) \
                        or (store.settings().owner_phone and party.phone == store.settings().owner_phone):
                    raise InvalidJob("message sender invalid")
                received = self._clock()
                raw = RawInput(id=store.new_id("raw"), party_id=party.id, channel=Channel(claim.channel),
                               text=claim.text, received_at=received)
                store.save_raw_input(raw)
                event = AgentEvent(id=f"evt_{claim.job_id}_{claim.attempt}", kind=EventKind.inbound_message,
                                   party_id=party.id, raw_input_id=raw.id, text=claim.text, created_at=received)
            elif claim.kind == "owner_message":
                # Same provenance as baseline POST /owner/instruction: the instruction is stored unchanged as a
                # dashboard-channel RawInput first, so writtenness (is_written) and the audit trail match local.
                received = self._clock()
                raw = RawInput(id=store.new_id("raw"), party_id=None, channel=Channel.dashboard,
                               text=claim.text, received_at=received)
                store.save_raw_input(raw)
                event = AgentEvent(id=f"evt_{claim.job_id}_{claim.attempt}", kind=EventKind.owner_message,
                                   raw_input_id=raw.id, text=claim.text, created_at=received)
            elif claim.kind == "enquiry_created":
                from shared.models import Enquiry
                if not claim.enquiry:
                    raise InvalidJob("enquiry payload missing")
                enquiry = Enquiry(created_at=self._clock(), **claim.enquiry)
                store.add_enquiry(enquiry)
                event = AgentEvent(id=f"evt_{claim.job_id}_{claim.attempt}", kind=EventKind.enquiry_created,
                                   enquiry_id=enquiry.id, created_at=enquiry.created_at)
            else:
                raise InvalidJob("message kind invalid")
            run = run_with_business_identity(identity, run_agent, event, store, llm,
                                             hosted_registry(self._registry_factory()))
        except BusinessIdentityUnavailable:
            return self._finish(claim, "failed", 0, None, "business_identity")
        except FenceRefused as e:
            return self._after_fence(claim, lease, llm, e.reason)
        except Exception as e:  # noqa: BLE001 - setup or agent failure: never replay blindly
            if lease.lost:
                return "lost"
            return self.repo.release(claim, units=llm.calls if llm else 0,
                                     reason=("shutdown" if self._stop.is_set() else type(e).__name__)) or "lost"
        finally:
            beat_stop.set()
            hb.join(5)
        units = llm.calls
        reason = llm.stop_reason
        if lease.lost:
            return "lost"
        if reason == "cancelled" or lease.cancelled:
            return self._finish(claim, "cancelled", units, run.id, "cancelled")
        if reason == "shutdown":
            return self.repo.release(claim, units=units, reason="shutdown") or "lost"
        if reason in ("deadline", "unit_cap"):
            return self._finish(claim, "failed", units, run.id, reason)
        if run.status in ("error", "budget_exceeded"):
            # The run itself failed (provider error after retries, or the loop's step/token budget): the job must
            # not report success. The sanitized reason is the run status; detail stays in the run's stored steps.
            return self._finish(claim, "failed", units, run.id, run.status)
        return self._finish(claim, "succeeded", units, run.id, None)

    def _after_fence(self, claim: Claim, lease: _Lease, llm, reason: str) -> str:
        units = llm.calls if llm else 0
        if reason == "lease" or lease.lost:
            return "lost"
        if reason == "cancelled":
            return self._finish(claim, "cancelled", units, None, "cancelled")
        if reason == "authority":
            return self._finish(claim, "failed", units, None, "authority_revoked")
        return self.repo.release(claim, units=units, reason="fence_unavailable") or "lost"

    def _finish(self, claim, state, units, run_id, error) -> str:
        return state if self.repo.finish(claim, state=state, units=units, run_id=run_id, error=error) else "lost"


def build_execution(engines, policy: ExecutionPolicy, *, directory, stores, llm_factory, clock=cp.utc_now,
                    registry_factory: Callable[[], object] = _default_registry) -> HostedExecution:
    """The hosted execution service on the CONTROL engine (jobs, quotas) and the shared runtime store resolver."""
    repo = JobRepository(engines.control, policy, clock=clock)
    return HostedExecution(repo, directory=directory, stores=stores, llm_factory=llm_factory,
                           registry_factory=registry_factory, clock=clock)


__all__ = ["ExecutionPolicy", "JobRepository", "HostedExecution", "FencedStore", "MeteredLLM", "Claim",
           "build_execution", "ExecutionError", "ExecutionUnavailable", "QuotaExhausted", "QueueFull",
           "IdempotencyConflict", "JobNotFound", "InvalidJob", "FenceRefused", "ExecutionStopped", "job_view",
           "new_job_id", "CLAIM_LOCK_KEY"]
