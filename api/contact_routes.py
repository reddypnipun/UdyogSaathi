"""Owner-only hosted contact API. The workspace, membership, Origin and CSRF are bound by workspace middleware."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from api import contact_management as cm
from api import workspace_context as wc
from api.auth_routes import _json_body
from api.auth import SessionAuth

router = APIRouter()
BODY_LIMIT = 2048


def _scope(request: Request):
    if not wc.is_hosted():
        raise HTTPException(404)
    scope = wc.require_scope()
    runtime = wc.active_runtime(request.app)
    if runtime is None or scope.principal is None or not scope.principal.has(wc.CONFIGURE):
        raise HTTPException(403, "contact access refused")
    return scope, runtime


async def _work(request: Request, operation):
    scope, runtime = _scope(request)

    def in_worker():
        with runtime.operation():  # count the worker through cancellation and shutdown
            return operation(scope)

    try:
        return await run_in_threadpool(in_worker)
    except cm.ContactMissing:
        raise HTTPException(404, "contact not found") from None
    except cm.ContactConflict:
        raise HTTPException(409, "contact changed; reload before updating") from None
    except cm.InvalidContact as exc:
        raise HTTPException(422, str(exc)) from None
    except Exception:  # database and driver errors can contain values; never echo them
        raise HTTPException(503, "contacts temporarily unavailable") from None


@router.get("/contacts")
async def list_contacts(request: Request, limit: int = Query(50, ge=1, le=100),
                        offset: int = Query(0, ge=0, le=10000)):
    return await _work(request, lambda scope: [cm.view(p, trial=scope.kind == "trial") for p in
                                               cm.list_page(scope.store, offset=offset, limit=limit)])


@router.get("/contacts/owner")
async def get_owner_contact(request: Request):
    def read(scope):
        return {"phone": scope.config.owner_phone or None, "fictional_trial": scope.kind == "trial",
                "identity_verified": False, "consent_recorded": False}
    return await _work(request, read)


@router.patch("/contacts/owner")
async def update_owner_contact(request: Request):
    scope, runtime = _scope(request)
    if scope.kind != "business":
        raise HTTPException(403, "owner contact unavailable")
    data = await _json_body(request, BODY_LIMIT)
    if not isinstance(data, dict) or set(data) - {"phone", "region"} or "phone" not in data:
        raise HTTPException(422, "owner contact fields are invalid")
    try:
        phone = cm.canonical_phone(data["phone"], data.get("region"))
    except cm.InvalidContact as exc:
        raise HTTPException(422, str(exc)) from None
    auth = runtime.authenticator
    if not isinstance(auth, SessionAuth):
        raise HTTPException(503, "owner contact unavailable")

    def write(active):
        if not auth.control.set_owner_phone(active.workspace_id, phone, auth._clock):  # noqa: SLF001 - same clock
            raise cm.ContactConflict("workspace changed")
        return {"phone": phone or None, "fictional_trial": False, "identity_verified": False,
                "consent_recorded": False}
    return await _work(request, write)


@router.get("/contacts/{party_id}")
async def get_contact(request: Request, party_id: str):
    def read(scope):
        if not cm.PARTY_ID_RE.fullmatch(party_id):
            raise cm.ContactMissing("contact not found")
        p = scope.store.get_party(party_id)
        if p is None or p.type not in cm.CONTACT_TYPES:
            raise cm.ContactMissing("contact not found")
        return cm.view(p, trial=scope.kind == "trial")
    return await _work(request, read)


@router.post("/contacts")
async def create_contact(request: Request):
    scope, _runtime = _scope(request)
    data = await _json_body(request, BODY_LIMIT)
    try:
        party = cm.parse_create(data)
    except cm.InvalidContact as exc:
        raise HTTPException(422, str(exc)) from None
    body = await _work(request, lambda active: cm.view(cm.create(active.store, party), trial=active.kind == "trial"))
    return JSONResponse(body, status_code=201)


@router.patch("/contacts/{party_id}")
async def update_contact(request: Request, party_id: str):
    _scope(request)
    data = await _json_body(request, BODY_LIMIT)
    try:
        expected, changes = cm.parse_patch(data)
    except cm.InvalidContact as exc:
        raise HTTPException(422, str(exc)) from None
    return await _work(request, lambda scope: cm.view(
        cm.replace(scope.store, party_id, expected, changes, actor=scope.principal.user_id), trial=scope.kind == "trial"))
