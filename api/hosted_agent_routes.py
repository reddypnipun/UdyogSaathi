"""Hosted agent job routes (Batch 5.8). OWNER: Tarang. Hosted only (404 locally; local agent routes are unchanged).

  POST /hosted/agent/jobs              operate  {"text": str, "idempotency_key": [A-Za-z0-9_-]{8,64}}
                                                 201 new job | 200 the same job again (repeat of the same request)
  GET  /hosted/agent/jobs/{job_id}     read     pure read: never executes, claims, recovers or settles anything
  POST /hosted/agent/jobs/{job_id}/cancel  operate  queued -> cancelled; running -> cancel requested

Admission and cancellation run IN the transaction of api.consequential.owner_fence (capability OPERATE): the account,
session, workspace and membership are locked and re-checked, and the job and its quota reservation are written and
committed, in ONE control-schema transaction (both live in the control schema; no second transaction is involved).
An ambiguous commit (the connection lost during COMMIT) is safe to retry with the same idempotency key.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from api import hosted_execution as hx, workspace_context as wc
from api.auth import SessionAuth
from api.auth_routes import _json_body
from api.consequential import ConsequentialRefused, clock_of, owner_fence

log = logging.getLogger(__name__)
router = APIRouter()
JOB_BODY_LIMIT = 4096
_STATUS = {hx.QuotaExhausted: 429, hx.QueueFull: 429, hx.IdempotencyConflict: 409, hx.JobNotFound: 404,
           hx.InvalidJob: 422, hx.ExecutionUnavailable: 503}


def _run(request: Request, operation):
    scope = wc.require_scope()
    runtime = wc.active_runtime(request.app)
    if runtime is None or runtime.execution is None or scope.principal is None \
            or not isinstance(runtime.authenticator, SessionAuth):
        raise HTTPException(503, "agent execution is not available")
    auth = runtime.authenticator
    try:
        with runtime.operation():
            return operation(scope, runtime.execution.repo, auth)
    except hx.ExecutionError as exc:
        status = next((s for t, s in _STATUS.items() if isinstance(exc, t)), 503)
        raise HTTPException(status, str(exc) if status != 503 else "agent execution is not available") from None
    except ConsequentialRefused:
        raise HTTPException(409, "authorization changed or unavailable") from None
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - type only
        log.error("agent job route failed (%s)", type(exc).__name__)
        raise HTTPException(503, "agent execution is not available") from None


def _hosted() -> None:
    if not wc.is_hosted():
        raise HTTPException(404)


@router.post("/hosted/agent/jobs")
async def submit(request: Request):
    _hosted()
    data = await _json_body(request, JOB_BODY_LIMIT)
    if not isinstance(data, dict) or set(data) != {"text", "idempotency_key"}:
        raise HTTPException(422, "job request invalid")

    def admit(scope, repo, auth):
        with owner_fence(auth.control, scope, capability=wc.OPERATE, clock=clock_of(auth)) as fence:
            out = repo.admit(workspace_id=scope.workspace_id, workspace_kind=scope.kind,
                             user_id=scope.principal.user_id, idempotency_key=data["idempotency_key"],
                             text_=data["text"], conn=fence.conn)
            fence.conn.commit()
            return out

    job, created = await run_in_threadpool(wc.bind_to_current_context(_run), request, admit)
    return JSONResponse({**job, "created": created}, status_code=201 if created else 200)


@router.get("/hosted/agent/jobs/{job_id}")
async def status(request: Request, job_id: str):
    _hosted()
    return await run_in_threadpool(wc.bind_to_current_context(_run), request,
                                   lambda scope, repo, _auth: repo.get(scope.workspace_id, job_id))


@router.post("/hosted/agent/jobs/{job_id}/cancel")
async def cancel(request: Request, job_id: str):
    _hosted()

    def do(scope, repo, auth):
        with owner_fence(auth.control, scope, capability=wc.OPERATE, clock=clock_of(auth)) as fence:
            out = repo.cancel(scope.workspace_id, job_id, conn=fence.conn)
            fence.conn.commit()
            return out

    return await run_in_threadpool(wc.bind_to_current_context(_run), request, do)
