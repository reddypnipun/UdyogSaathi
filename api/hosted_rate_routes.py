"""Owner-scoped hosted rate decisions using the original guarded rate update."""
from __future__ import annotations

import logging
import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select

from api import workspace_context as wc
from api.auth import SessionAuth
from api.consequential import ConcurrentChange, ConsequentialRefused, authorized_write, clock_of
from api.store_sql import SqlStore, decide_statement, freight_rates, rates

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
            return decide_rate(scope, runtime.authenticator.control, rate_id, confirm,
                               clock=clock_of(runtime.authenticator))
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
