"""Hosted HTTP adapter for owner approvals, recipient permission and manual WhatsApp delivery (Batch 5.7). OWNER: Tarang.

Hosted only (404 locally: the local routes in api.approvals and api.manual, with their localhost-only manual mode, are
unchanged and are refused in hosted mode by the route policy). Admission is api.workspace_context.ROUTE_POLICY (deny by
default; session, CSRF and Origin are checked there); each operation then re-validates its authority INSIDE the
transaction that commits it (api.consequential.authorized_write: one PostgreSQL transaction). Nothing here sends a
message.

  GET  /hosted/approvals/{id}/review        decide   read-only review (+ review_revision when it can be approved)
  POST /hosted/approvals/{id}/decide        decide   {"approved": bool, "expected_review"?: hex64, "note"?: str}
  POST /hosted/approvals/{id}/whatsapp-link decide   Click-to-Chat link (never proof of sending)
  POST /hosted/approvals/{id}/manual-sent   decide   the owner's own report that they sent it (never verified)
  GET  /hosted/approvals/{id}/audit         decide   audit history (read-only)
  PUT  /contacts/{id}/permission            configure {"attest": bool, "expected_revision": hex64}
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool

from api import hosted_approvals as ha, workspace_context as wc
from api.auth import SessionAuth
from api.auth_routes import _json_body
from api.consequential import ConcurrentChange, ConsequentialRefused, clock_of

log = logging.getLogger(__name__)
router = APIRouter()
DECISION_BODY_LIMIT, PERMISSION_BODY_LIMIT = 1024, 512


def _execute(request: Request, operation):
    """Runs in a worker thread: the scope, the runtime's operation count and the fenced operation."""
    scope = wc.require_scope()
    runtime = wc.active_runtime(request.app)
    if runtime is None or scope.principal is None or not isinstance(runtime.authenticator, SessionAuth):
        raise HTTPException(403, "approval unavailable")
    auth = runtime.authenticator
    try:
        with runtime.operation():
            return operation(scope, auth.control, clock_of(auth))
    except ha.HostedApprovalRefused as exc:
        raise HTTPException(exc.status, exc.message) from None
    except ConcurrentChange:
        raise HTTPException(409, "changed concurrently: review again") from None
    except ConsequentialRefused:
        raise HTTPException(409, "authorization changed or unavailable") from None
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - never reflected; the type only is logged
        log.error("hosted approval operation failed (%s)", type(exc).__name__)
        raise HTTPException(503, "approval temporarily unavailable") from None


def _hosted() -> None:
    if not wc.is_hosted():
        raise HTTPException(404)


@router.get("/hosted/approvals/{approval_id}/review")
async def review(request: Request, approval_id: str):
    _hosted()
    return await run_in_threadpool(wc.bind_to_current_context(_execute), request,
                                   lambda scope, _control, _clock: ha.review(scope, approval_id))


@router.get("/hosted/approvals/{approval_id}/audit")
async def audit(request: Request, approval_id: str):
    _hosted()
    return await run_in_threadpool(wc.bind_to_current_context(_execute), request,
                                   lambda scope, _control, _clock: ha.audit_trail(scope, approval_id))


@router.put("/contacts/{party_id}/permission")
async def permission(request: Request, party_id: str):
    _hosted()
    data = await _json_body(request, PERMISSION_BODY_LIMIT)
    if not isinstance(data, dict) or set(data) != {"attest", "expected_revision"} or type(data["attest"]) is not bool:
        raise HTTPException(422, "permission request invalid")
    return await run_in_threadpool(wc.bind_to_current_context(_execute), request, lambda s, c, clk: ha.set_permission(
        s, c, party_id, attest=data["attest"], expected_revision=data["expected_revision"], clock=clk))


@router.post("/hosted/approvals/{approval_id}/decide")
async def decide(request: Request, approval_id: str):
    _hosted()
    data = await _json_body(request, DECISION_BODY_LIMIT)
    if (not isinstance(data, dict) or set(data) - {"approved", "expected_review", "note"} or "approved" not in data
            or type(data["approved"]) is not bool):
        raise HTTPException(422, "decision request invalid")
    return await run_in_threadpool(wc.bind_to_current_context(_execute), request, lambda s, c, clk: ha.decide(
        s, c, approval_id, approved=data["approved"], expected_review=data.get("expected_review"),
        note=data.get("note"), clock=clk))


@router.post("/hosted/approvals/{approval_id}/whatsapp-link")
async def whatsapp_link(request: Request, response: Response, approval_id: str):
    _hosted()
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(wc.bind_to_current_context(_execute), request,
                                   lambda s, c, clk: ha.whatsapp_link(s, c, approval_id, clock=clk))


@router.post("/hosted/approvals/{approval_id}/manual-sent")
async def owner_confirmed_sent(request: Request, approval_id: str):
    _hosted()
    return await run_in_threadpool(wc.bind_to_current_context(_execute), request,
                                   lambda s, c, clk: ha.owner_confirmed_sent(s, c, approval_id, clock=clk))
