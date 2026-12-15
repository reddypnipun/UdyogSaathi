"""The four authentication endpoints (Batch 5.4e). OWNER: Tarang. Hosted mode only: every one is 404 in local mode.

  POST /auth/login       public (ROUTE_POLICY): exact Origin, JSON only, bounded body -> SessionAuth.login in a worker
                         thread counted by HostedRuntime.operation() -> Set-Cookie __Host-udyog_session + the session
                         view (with its CSRF token). The token itself is never in a body, URL or log.
  POST /auth/logout      authenticated (the middleware verified the session, Origin and CSRF): revoke THIS session,
                         clear the cookie.
  GET  /auth/session     authenticated: account, memberships (workspace id, role, kind, state, unit name), the
                         server-side selected workspace and the session-bound CSRF token.
  POST /auth/workspace   authenticated (Origin + CSRF): select a workspace the account is an ACTIVE member of; stored on
                         the server-side session. JSON {"workspace_id": "..."}, bounded body.
  GET  /auth/registration  public (5.5): {"enabled", "kinds", "business_verification": "mock"}.
  POST /auth/register      public (5.5), exact Origin, JSON only, bounded body, durably throttled, bounded concurrency:
                         creates an account and its OWN new workspace (owner). 201, NO session: log in next. 404 when
                         registration is disabled or the kind is not offered; 422 policy; 409 username unavailable;
                         429 throttled; 503 capacity / busy / failed (nothing kept).

Frontend contract (5.9), same-origin deployment behind one reverse proxy:
  * fetch with credentials "same-origin" (the default); never read or store the session token (it is HttpOnly);
  * after login and after every GET /auth/session, keep csrf_token in memory only and send it as X-CSRF-Token on every
    POST/PUT/PATCH/DELETE; the browser sends Origin itself;
  * every workspace-scoped request sends X-Udyog-Workspace: <the workspace id this screen shows>. The server refuses
    (409) if it is not the session's current selection (another tab switched workspace): reload GET /auth/session and
    re-render instead of retrying blindly;
  * 401 = signed out (show login); 403 = refused; 409 = workspace changed; 429 = throttled; 503 = try again later.

Every response is Cache-Control: no-store. Errors are generic and never echo a submitted value.
"""
from __future__ import annotations

import json
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from api import workspace_context as wc
from api.auth import (AuthBusy, AuthFailed, AuthThrottled, SessionAuth, cleared_session_cookie, session_cookie,
                      session_token_from, single_header)

log = logging.getLogger(__name__)
router = APIRouter()

LOGIN_BODY_LIMIT = 4096
SELECT_BODY_LIMIT = 1024
NO_STORE = {"Cache-Control": "no-store"}
BAD_REQUEST = "Invalid request."


def _reply(status: int, body: dict, *, cookie: Optional[str] = None,
           retry_after: Optional[int] = None) -> JSONResponse:
    headers = dict(NO_STORE)
    if isinstance(retry_after, int) and retry_after > 0:
        headers["Retry-After"] = str(retry_after)  # a temporary cooldown, never a permanent refusal
    resp = JSONResponse(body, status_code=status, headers=headers)
    if cookie is not None:
        resp.headers.append("set-cookie", cookie)
    return resp


def _refused(exc: BaseException) -> JSONResponse:
    if isinstance(exc, AuthFailed):
        return _reply(401, {"detail": str(exc)})
    if isinstance(exc, AuthThrottled):
        return _reply(429, {"detail": str(exc)}, retry_after=exc.retry_after)
    if isinstance(exc, AuthBusy):
        return _reply(503, {"detail": str(exc)})
    if isinstance(exc, wc.HostedModeUnavailable):
        return _reply(503, {"detail": wc.UNAVAILABLE})
    if isinstance(exc, wc.WorkspaceAccessRefused):
        status, detail = wc._refusal(exc)  # noqa: SLF001 - the one shared mapping
        return _reply(status, {"detail": detail})
    log.error("authentication request failed (%s)", type(exc).__name__)
    return _reply(503, {"detail": wc.WORKSPACE_UNAVAILABLE})


def _runtime(request: Request) -> tuple[wc.HostedRuntime, SessionAuth]:
    if not wc.is_hosted():
        raise HTTPException(404)
    runtime = wc.active_runtime(request.app)
    auth = runtime.authenticator if runtime is not None else None
    if not isinstance(auth, SessionAuth):
        raise HTTPException(503, wc.UNAVAILABLE, headers=NO_STORE)
    return runtime, auth


async def _json_body(request: Request, limit: int) -> dict:
    """Exactly one Content-Type of application/json; Content-Length (if any) and the bytes actually read both within
    `limit`; a JSON object. Anything else -> 400/413/415 with a generic message (the body is never echoed)."""
    headers = request.scope.get("headers") or ()
    ctype = single_header(headers, "content-type")
    if ctype is None or ctype.split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, BAD_REQUEST, headers=NO_STORE)
    length = single_header(headers, "content-length")
    if length is not None and (not length.isdigit() or int(length) > limit):
        raise HTTPException(413, BAD_REQUEST, headers=NO_STORE)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise HTTPException(413, BAD_REQUEST, headers=NO_STORE)
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(400, BAD_REQUEST, headers=NO_STORE) from None
    if not isinstance(data, dict):
        raise HTTPException(400, BAD_REQUEST, headers=NO_STORE)
    return data


def _view(auth: SessionAuth, principal: wc.Principal, *, csrf_token: str,
          selected: Optional[str] = None) -> dict:
    return {
        "user": {"user_id": principal.user_id, "username": principal.username},
        "memberships": [{"workspace_id": m.workspace_id, "role": m.role, "kind": m.kind, "state": m.state,
                         "unit_name": m.unit_name, "verification": m.verification}
                        for m in auth.memberships(principal)],
        "selected_workspace_id": selected,
        "csrf_token": csrf_token,
    }


@router.post("/auth/login")
async def login(request: Request):
    runtime, auth = _runtime(request)
    headers = request.scope.get("headers") or ()
    try:
        auth.origins.check(headers)  # exact trusted Origin, before the body is read
        replace = session_token_from(headers)  # this browser's previous session, revoked if login succeeds
    except wc.AuthenticationRequired:
        replace = None  # a malformed old cookie is simply replaced
    except wc.WorkspaceAccessRefused as e:
        return _refused(e)
    data = await _json_body(request, LOGIN_BODY_LIMIT)
    if set(data) != {"username", "password"}:
        raise HTTPException(400, BAD_REQUEST, headers=NO_STORE)
    client = (request.scope.get("client") or (None,))[0]

    def work():
        with runtime.operation():  # counted in THIS worker: shutdown never disposes the engines under it
            issued = auth.login(data["username"], data["password"], client=client, replace_token=replace)
            principal = wc.Principal(user_id=issued.user_id, username=issued.username)
            return issued, _view(auth, principal, csrf_token=issued.csrf_token,
                                 selected=issued.selected_workspace_id)
    try:
        issued, view = await run_in_threadpool(work)
    except Exception as e:  # noqa: BLE001 - mapped to generic answers
        return _refused(e)
    return _reply(200, view, cookie=session_cookie(issued.token))


@router.post("/auth/logout")
async def logout(request: Request):
    runtime, auth = _runtime(request)
    principal = wc.require_principal()

    def work():
        with runtime.operation():
            auth.logout(principal)
    try:
        await run_in_threadpool(work)
    except Exception as e:  # noqa: BLE001
        return _refused(e)
    return _reply(200, {"ok": True}, cookie=cleared_session_cookie())


@router.get("/auth/session")
async def session(request: Request):
    runtime, auth = _runtime(request)
    principal = wc.require_principal()

    def work():
        with runtime.operation():
            return _view(auth, principal, csrf_token=principal.csrf_token,
                         selected=principal.selected_workspace_id)
    try:
        return _reply(200, await run_in_threadpool(work))
    except Exception as e:  # noqa: BLE001
        return _refused(e)


# ---------------------------------------------------------------- 5.5 onboarding (public; disabled unless configured)
def _onboarding_refused(exc: BaseException) -> JSONResponse:
    from api import workspace_lifecycle as wl
    if isinstance(exc, wl.RegistrationThrottled):
        return _reply(429, {"detail": str(exc)}, retry_after=exc.retry_after)
    for kind, status in ((wl.RegistrationClosed, 404), (wl.InvalidRegistration, 422), (wl.UsernameUnavailable, 409),
                         (wl.CapacityReached, 503), (wl.RegistrationBusy, 503),
                         (wl.ProvisioningFailed, 503)):
        if isinstance(exc, kind):
            return _reply(status, {"detail": str(exc)})
    return _refused(exc)


@router.get("/auth/registration")
async def registration_info(request: Request):
    """Which onboarding paths are open. {"enabled": false, "kinds": []} when registration is disabled."""
    runtime, _auth = _runtime(request)
    onboarding = runtime.onboarding
    body = onboarding.available() if onboarding is not None else {"enabled": False, "kinds": [],
                                                                  "business_verification": "mock"}
    return _reply(200, body)


@router.post("/auth/register")
async def register(request: Request):
    """Create an account AND its own new workspace (owner). No session is created: the client logs in next.
    JSON {"kind": "business"|"trial", "username", "password", "business": {"unit_name", "city"?, "gstin"?}}
    ("business" only for kind business)."""
    from api import workspace_lifecycle as wl
    runtime, auth = _runtime(request)
    onboarding = runtime.onboarding
    if onboarding is None:
        return _onboarding_refused(wl.RegistrationClosed())
    try:
        auth.origins.check(request.scope.get("headers") or ())  # exact trusted Origin, before the body is read
    except wc.WorkspaceAccessRefused as e:
        return _refused(e)
    data = await _json_body(request, wl.REGISTRATION_BODY_LIMIT)
    if not {"kind", "username", "password"} <= set(data) <= {"kind", "username", "password", "business"}:
        raise HTTPException(400, BAD_REQUEST, headers=NO_STORE)
    client = (request.scope.get("client") or (None,))[0]

    def work():
        with runtime.operation():
            return onboarding.register(kind=data["kind"], username=data["username"], password=data["password"],
                                       business=data.get("business"), client=client)
    try:
        done = await run_in_threadpool(work)
    except Exception as e:  # noqa: BLE001 - mapped to fixed answers
        return _onboarding_refused(e)
    return _reply(201, {"username": done.username, "workspace_id": done.workspace_id, "kind": done.kind,
                        "verification": done.verification, "verification_is_mock": True, "next": "login"})


@router.post("/auth/workspace")
async def select_workspace(request: Request):
    runtime, auth = _runtime(request)
    principal = wc.require_principal()
    data = await _json_body(request, SELECT_BODY_LIMIT)
    if set(data) != {"workspace_id"}:
        raise HTTPException(400, BAD_REQUEST, headers=NO_STORE)
    workspace_id = data["workspace_id"]

    def work():
        with runtime.operation():
            auth.select_workspace(principal, workspace_id)
            return _view(auth, principal, csrf_token=principal.csrf_token, selected=workspace_id)
    try:
        return _reply(200, await run_in_threadpool(work))
    except Exception as e:  # noqa: BLE001
        return _refused(e)
