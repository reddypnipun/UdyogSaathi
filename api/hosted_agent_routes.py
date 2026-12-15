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
from shared.models import PartyType

log = logging.getLogger(__name__)
router = APIRouter()
JOB_BODY_LIMIT = 8192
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


@router.post("/hosted/agent/import")
async def import_message(request: Request):
    """Owner-reviewed WhatsApp text or transcript, bound to a real workspace contact before durable admission."""
    _hosted()
    data = await _json_body(request, JOB_BODY_LIMIT)
    if (not isinstance(data, dict) or set(data) != {"party_id", "text", "channel", "idempotency_key"}
            or not isinstance(data.get("party_id"), str) or not data["party_id"] or len(data["party_id"]) > 100
            or not isinstance(data.get("text"), str) or not isinstance(data.get("idempotency_key"), str)
            or data.get("channel") not in ("manual_text", "manual_voice")):
        raise HTTPException(422, "import request invalid")

    def admit(scope, repo, auth):
        with owner_fence(auth.control, scope, capability=wc.DECIDE, clock=clock_of(auth)) as fence:
            party = scope.store.get_party(data["party_id"])
            if (party is None or party.type not in (PartyType.supplier, PartyType.transporter, PartyType.buyer)
                    or (scope.config.owner_phone and party.phone == scope.config.owner_phone)):
                raise HTTPException(422, "choose a supplier, transporter or buyer contact")
            out = repo.admit(workspace_id=scope.workspace_id, workspace_kind=scope.kind,
                             user_id=scope.principal.user_id, idempotency_key=data["idempotency_key"],
                             text_=data["text"], party_id=party.id, channel=data["channel"], conn=fence.conn)
            fence.conn.commit()
            return out

    job, created = await run_in_threadpool(wc.bind_to_current_context(_run), request, admit)
    return JSONResponse({**job, "created": created}, status_code=201 if created else 200)


@router.post("/hosted/enquiries")
async def create_enquiry(request: Request):
    """Direct enquiry creation (the baseline POST /enquiries workflow, workspace-scoped): the row is stored and
    costed by a durable enquiry_created job using the same agent + engine path as local. Owner-only (DECIDE)."""
    _hosted()
    data = await _json_body(request, JOB_BODY_LIMIT)
    allowed = {"buyer_id", "product", "qty", "spec", "deadline", "place", "freight_payer",
               "outbound_freight_per_piece", "buyer_price", "idempotency_key"}
    if not isinstance(data, dict) or set(data) - allowed or "idempotency_key" not in data             or not {"product", "qty"} <= set(data):
        raise HTTPException(422, "enquiry request invalid")
    from decimal import Decimal, InvalidOperation
    from secrets import token_hex
    from pydantic import ValidationError
    from shared.models import Enquiry as EnquiryModel
    enquiry_fields = {k: v for k, v in data.items() if k != "idempotency_key"}
    enquiry_id = f"enq_{token_hex(10)}"
    try:
        from datetime import datetime, timezone
        probe = EnquiryModel(id=enquiry_id, created_at=datetime.now(timezone.utc), **enquiry_fields)
    except (ValidationError, TypeError, ValueError, InvalidOperation):
        raise HTTPException(422, "enquiry request invalid") from None

    def admit(scope, repo, auth):
        with owner_fence(auth.control, scope, capability=wc.DECIDE, clock=clock_of(auth)) as fence:
            if probe.buyer_id is not None:
                buyer = scope.store.get_party(probe.buyer_id)
                if buyer is None or buyer.type != PartyType.buyer:
                    raise HTTPException(422, "choose a buyer contact")
            payload = probe.model_dump(mode="json", exclude={"created_at"})
            out = repo.admit(workspace_id=scope.workspace_id, workspace_kind=scope.kind,
                             user_id=scope.principal.user_id, idempotency_key=data["idempotency_key"],
                             text_=f"{probe.qty} {probe.product}", conn=fence.conn, enquiry=payload)
            fence.conn.commit()
            return out

    job, created = await run_in_threadpool(wc.bind_to_current_context(_run), request, admit)
    return JSONResponse({**job, "enquiry_id": enquiry_id, "created": created},
                        status_code=201 if created else 200)



@router.get("/hosted/recipes")
def list_recipes(request: Request):
    """The workspace recipe book (owner-only): products the engine can cost, incl. the seeded defaults."""
    _hosted()
    scope = wc.require_scope()
    return [r.model_dump(mode="json") for r in scope.store.list_recipes()]


@router.post("/hosted/recipes")
async def save_recipe(request: Request):
    """Create or update one product recipe (owner-only, DECIDE): material, kg per piece and conversion cost.
    Costing itself is unchanged (engine.cost_enquiry via recipe_for/find_recipe); this only maintains the book.
    Originally recipes came only from the seed file; hosted owners have no seed file to edit, so this is the
    smallest workspace-scoped equivalent (one authorized write, upsert by product)."""
    _hosted()
    data = await _json_body(request, JOB_BODY_LIMIT)
    if not isinstance(data, dict):
        raise HTTPException(422, "recipe request invalid")
    from pydantic import ValidationError
    from shared.models import Recipe
    try:
        recipe = Recipe(**data)
    except (ValidationError, TypeError, ValueError):
        raise HTTPException(422, "recipe request invalid") from None
    if not recipe.product.strip() or not recipe.material.strip()             or recipe.kg_per_piece <= 0 or recipe.conversion_cost_per_piece < 0:
        raise HTTPException(422, "recipe needs a product, a material, kg per piece above zero and a conversion cost of zero or more")

    def save(scope_, _repo, auth):
        from api.consequential import authorized_write
        from api.store_sql import SqlStore, _values, recipes as recipes_table
        if not isinstance(scope_.store, SqlStore) or scope_.store.workspace is None:
            raise HTTPException(403, "recipe saving unavailable")
        with authorized_write(auth.control, scope_, scope_.store, capability=wc.DECIDE, clock=clock_of(auth)) as conn:
            scope_.store._upsert(conn, recipes_table, _values(recipe), "product")
        return recipe.model_dump(mode="json")

    # Execution runtime is not required for a settings-style write; only the authenticator/fence is.
    scope = wc.require_scope()
    runtime = wc.active_runtime(request.app)
    if runtime is None or scope.principal is None or not isinstance(runtime.authenticator, SessionAuth):
        raise HTTPException(503, "recipe saving unavailable")
    auth = runtime.authenticator
    try:
        with runtime.operation():
            return await run_in_threadpool(wc.bind_to_current_context(lambda s, a: save(s, None, a)), scope, auth)
    except ConsequentialRefused:
        raise HTTPException(409, "authorization changed or unavailable") from None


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
