"""Owner-scoped hosted rate decisions using the original guarded rate update."""
from __future__ import annotations

import logging
import hashlib
import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select

from api import workspace_context as wc
from api.auth import SessionAuth
from api.consequential import ConcurrentChange, ConsequentialRefused, authorized_write, clock_of, owner_fence
from api.store_sql import SqlStore, decide_statement, freight_rates, rates
from pydantic import BaseModel
from shared.models import FreightRate

router = APIRouter()
log = logging.getLogger(__name__)
RATE_ID = re.compile(r"[A-Za-z0-9_-]{1,100}\Z")


def _decide(request: Request, rate_id: str, confirm: bool):
    scope = wc.require_scope()
    runtime = wc.active_runtime(request.app)
    if (runtime is None or scope.principal is None or not isinstance(scope.store, SqlStore)
            or scope.store.workspace is None or not isinstance(runtime.authenticator, SessionAuth)):
        raise HTTPException(403, "rate decision unavailable")
    try:
        with runtime.operation():
            result = decide_rate(scope, runtime.authenticator.control, rate_id, confirm,
                                 clock=clock_of(runtime.authenticator))
            if result["status"] == "rejected" and runtime.execution is not None:
                try:
                    _queue_rejection_followup(scope, runtime, rate_id)
                except Exception as exc:  # the rate decision already committed and must stand
                    log.warning("rate rejection follow-up unavailable (%s)", type(exc).__name__)
            return result
    except (ConcurrentChange, ConsequentialRefused):
        raise HTTPException(409, "authorization changed or unavailable") from None
    except HTTPException:
        raise
    except Exception as exc:
        log.error("hosted rate decision failed (%s)", type(exc).__name__)
        raise HTTPException(503, "rate decision temporarily unavailable") from None


def decide_rate(scope, control, rate_id: str, confirm: bool, *, clock):
    """One original guarded rate decision inside the hosted atomic owner authorization boundary."""
    if not isinstance(rate_id, str) or not RATE_ID.fullmatch(rate_id):
        raise HTTPException(404, "rate not found")
    if not isinstance(scope.store, SqlStore) or scope.store.workspace is None:
        raise HTTPException(403, "rate decision unavailable")
    with authorized_write(control, scope, scope.store, capability=wc.DECIDE, clock=clock) as conn:
        for table in (rates, freight_rates):
            if conn.execute(decide_statement(table, rate_id, confirm)).rowcount == 1:
                return {"ok": True, "status": "confirmed" if confirm else "rejected"}
        for table in (rates, freight_rates):
            row = conn.execute(select(table.c.confirmed_by_owner, table.c.rejected_by_owner)
                               .where(table.c.id == rate_id)).first()
            if row is None:
                continue
            if (confirm and row.confirmed_by_owner) or (not confirm and row.rejected_by_owner):
                return {"ok": True, "status": "already_confirmed" if confirm else "already_rejected"}
            raise HTTPException(409, "rate already decided")
        raise HTTPException(404, "rate not found")


def _queue_rejection_followup(scope, runtime, rate_id: str):
    """The original read-back correction prompt, admitted once under the existing job budget."""
    rate = scope.store.get_rate(rate_id)
    party = scope.store.get_party(rate.party_id) if rate else None
    what = (f"freight {rate.route_from} to {rate.route_to}" if isinstance(rate, FreightRate)
            else rate.material) if rate else "rate"
    text = (f"[button] The owner tapped Wrong on the read-back of rate {rate_id} "
            f"({party.name if party else 'unknown party'}, {what}). It is rejected and will never be used. "
            "Ask the owner what was wrong; do not stage it again.")
    auth = runtime.authenticator
    key = "rate-wrong-" + hashlib.sha256(rate_id.encode("utf-8")).hexdigest()[:40]
    with owner_fence(auth.control, scope, capability=wc.OPERATE, clock=clock_of(auth)) as fence:
        runtime.execution.repo.admit(workspace_id=scope.workspace_id, workspace_kind=scope.kind,
                                     user_id=scope.principal.user_id, idempotency_key=key,
                                     text_=text, conn=fence.conn)
        fence.conn.commit()


@router.post("/hosted/rates/{rate_id}/confirm")
async def confirm(request: Request, rate_id: str):
    if not wc.is_hosted():
        raise HTTPException(404)
    return await run_in_threadpool(wc.bind_to_current_context(_decide), request, rate_id, True)


@router.post("/hosted/rates/{rate_id}/reject")
async def reject(request: Request, rate_id: str):
    if not wc.is_hosted():
        raise HTTPException(404)
    return await run_in_threadpool(wc.bind_to_current_context(_decide), request, rate_id, False)


class GstTreatmentIn(BaseModel):
    gst_claimable: bool


def _set_gst(request: Request, rate_id: str, claimable: bool):
    """Guarded GST-treatment correction inside the same atomic owner boundary as confirm/reject:
    material rates only, never a rejected one, returns the previous treatment (nothing silent)."""
    from sqlalchemy import update as sa_update
    scope = wc.require_scope()
    runtime = wc.active_runtime(request.app)
    if (runtime is None or scope.principal is None or not isinstance(scope.store, SqlStore)
            or scope.store.workspace is None or not isinstance(runtime.authenticator, SessionAuth)):
        raise HTTPException(403, "rate decision unavailable")
    if not RATE_ID.fullmatch(rate_id):
        raise HTTPException(404, "rate not found")
    try:
        with runtime.operation():
            with authorized_write(runtime.authenticator.control, scope, scope.store,
                                  capability=wc.DECIDE, clock=clock_of(runtime.authenticator)) as conn:
                row = conn.execute(select(rates.c.gst_claimable, rates.c.rejected_by_owner)
                                   .where(rates.c.id == rate_id)).first()
                if row is None:
                    raise HTTPException(404, "material rate not found")
                if row.rejected_by_owner:
                    raise HTTPException(409, "a rejected rate's GST treatment cannot be changed")
                previous = bool(row.gst_claimable)
                conn.execute(sa_update(rates).where(rates.c.id == rate_id)
                             .values(gst_claimable=bool(claimable)))
                return {"ok": True, "rate_id": rate_id, "gst_claimable": bool(claimable),
                        "previous_gst_claimable": previous}
    except (ConcurrentChange, ConsequentialRefused):
        raise HTTPException(409, "authorization changed or unavailable") from None
    except HTTPException:
        raise
    except Exception as exc:
        log.error("hosted GST treatment failed (%s)", type(exc).__name__)
        raise HTTPException(503, "rate decision temporarily unavailable") from None


@router.post("/hosted/rates/{rate_id}/gst-treatment")
async def gst_treatment(request: Request, rate_id: str, body: GstTreatmentIn):
    if not wc.is_hosted():
        raise HTTPException(404)
    return await run_in_threadpool(wc.bind_to_current_context(_set_gst), request, rate_id,
                                   body.gst_claimable)
