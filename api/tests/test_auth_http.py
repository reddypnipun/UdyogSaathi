"""Batch 5.4d/5.4e: the authenticated hosted HTTP surface end to end. OFFLINE. OWNER: Tarang.

System under test, all production code: api.main (middleware order, ModeCORS hosted branch, routers),
api.workspace_context (ROUTE_POLICY, middleware, HostedRuntime incl. operation()/drain), api.auth_routes,
api.auth.SessionAuth and api.control_plane (ControlPlane, ControlPlaneDirectory). Test doubles, and only these:
in-memory workspace stores (no workspace database) and a SQLite control-plane file (api/tests/control_sqlite.py).
The hosted gate is opened only inside these fixtures, on an isolated runtime; HOSTED_ACTIVATION_ENABLED stays False.
"""
from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import api.auth as auth
import api.control_plane as cp
import api.workspace_context as wc
from api import deps, main
from api.tests.control_sqlite import Clock, control_engines
from api.tests.test_workspace_context import (GLOBAL_OWNER, OWNER_A, OWNER_B, SCHEMA_A, SCHEMA_B, DictDirectory,
                                              MemoryStores, TokenMembership, _route_samples, seeded)
from shared.models import AgentRun, AgentStep, Enquiry, EnquiryResult, Recipe

ORIGIN = "https://app.example.test"
PW = "correct horse battery staple"


class GatedHasher(auth.CredentialHasher):
    """Production hasher; `gate` (if set) runs inside verify, in the worker thread."""
    gate = None

    def verify(self, stored, pw):
        if self.gate is not None:
            self.gate()
        return super().verify(stored, pw)


class RecordingOwner:
    def __init__(self):
        self.closed = 0

    def close(self):
        self.closed += 1


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.delenv(wc.MODE_ENV, raising=False)
    assert wc.HOSTED_ACTIVATION_ENABLED is False
    wc.deactivate_hosted(main.app)
    yield
    wc.deactivate_hosted(main.app)
    deps.close_store()


def _stores():
    a, b = seeded(OWNER_A), seeded(OWNER_B)
    for s, tag in ((a, "A"), (b, "B")):  # identical ids, different content
        s.add_enquiry(Enquiry(id="enq_same", buyer_id=None, product=f"bracket {tag}", qty=10, place="Pune",
                              freight_payer="buyer", created_at=datetime(2026, 12, 1)))
    return a, b


@pytest.fixture
def hosted(tmp_path, monkeypatch):
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setenv("OWNER_PHONE", GLOBAL_OWNER)
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    control, admin = control_engines(tmp_path)
    clock, hasher, owner = Clock(), GatedHasher(), RecordingOwner()
    ctl = cp.ControlPlane(control)
    adm = cp.ControlAdmin(admin, clock=clock)
    adm.register_workspace("wsA", SCHEMA_A, kind="business", unit_name="Alpha Fab", owner_phone=OWNER_A)
    adm.register_workspace("wsB", SCHEMA_B, kind="trial", unit_name="Beta Trial", owner_phone=OWNER_B)
    for name, memberships in (("asha", {"wsA": "owner"}), ("ravi", {"wsA": "member", "wsB": "owner"}),
                              ("meera", {"wsB": "member"})):
        adm.create_user(auth.new_user_id(), name, hasher.hash(auth.check_new_password(PW, name)))
        for w, role in memberships.items():
            adm.add_membership(name, w, role)
    sa = auth.SessionAuth(ctl, origins=auth.OriginPolicy([ORIGIN]), hasher=hasher, clock=clock,
                          throttle=cp.ThrottlePolicy(user_limit=5, addr_limit=50))
    a, b = _stores()
    stores = MemoryStores({"wsA": a, "wsB": b})
    runtime = wc.HostedRuntime(membership=sa, authenticator=sa, directory=cp.ControlPlaneDirectory(ctl),
                               stores=stores, owner=owner)
    wc.activate_hosted(main.app, runtime)
    client = TestClient(main.app, base_url=ORIGIN, raise_server_exceptions=False)
    ns = type("Hosted", (), {})()
    ns.__dict__.update(client=client, runtime=runtime, auth=sa, adm=adm, cp=ctl, clock=clock, hasher=hasher,
                       owner=owner, stores=stores, a=a, b=b, admin=admin)
    try:
        yield ns
    finally:
        wc.deactivate_hosted(main.app)
        hasher.gate = None
        runtime.close(timeout=5)
        control.dispose()
        admin.dispose()


def call(h, method, path, *, token=None, csrf=None, workspace=None, origin=ORIGIN, json_body=None, headers=None,
         content=None):
    """One request with exactly the security headers given (the client's cookie jar is cleared every time)."""
    h.client.cookies.clear()
    hdrs = dict(headers or {})
    if token is not None:
        hdrs["Cookie"] = f"{auth.SESSION_COOKIE}={token}"
    if csrf is not None:
        hdrs["X-CSRF-Token"] = csrf
    if workspace is not None:
        hdrs["X-Udyog-Workspace"] = workspace
    if origin is not None:
        hdrs["Origin"] = origin
    kw = {"headers": hdrs}
    if json_body is not None:
        kw["json"] = json_body
    if content is not None:
        kw["content"] = content
    return h.client.request(method, path, **kw)


def login(h, username="asha", password=PW, **kw):
    r = call(h, "POST", "/auth/login", json_body={"username": username, "password": password}, **kw)
    assert r.status_code == 200, r.text
    cookie = r.headers["set-cookie"]
    token = cookie.split(";", 1)[0].split("=", 1)[1]
    return token, r.json()


# ================================================================ login
def test_login_sets_a_host_prefixed_secure_httponly_lax_cookie_and_returns_no_token(hosted):
    r = call(hosted, "POST", "/auth/login", json_body={"username": "Asha", "password": PW})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    cookies = r.headers.get_list("set-cookie")
    assert len(cookies) == 1
    token = cookies[0].split(";", 1)[0].split("=", 1)[1]
    assert cookies[0] == f"__Host-udyog_session={token}; Max-Age=604800; Path=/; Secure; HttpOnly; SameSite=Lax"
    body = r.json()
    assert token not in r.text and set(body) == {"user", "memberships", "selected_workspace_id", "csrf_token"}
    assert body["user"]["username"] == "asha" and body["selected_workspace_id"] == "wsA"
    assert body["memberships"] == [{"workspace_id": "wsA", "role": "owner", "kind": "business", "state": "active",
                                    "unit_name": "Alpha Fab", "verification": "pending"}]  # 5.5: mock verification
    assert body["csrf_token"] == auth.csrf_token_for(token)
    assert "access-control-allow-origin" not in r.headers


@pytest.mark.parametrize("origin", [None, "null", "https://evil.example", "http://app.example.test",
                                    ORIGIN + "/", "https://app.example.test.evil.example"])
def test_login_requires_the_exact_trusted_origin(hosted, origin):
    r = call(hosted, "POST", "/auth/login", origin=origin, json_body={"username": "asha", "password": PW})
    assert r.status_code == 403 and r.json() == {"detail": wc.REQUEST_REFUSED} and "set-cookie" not in r.headers


def test_login_accepts_only_bounded_json_and_never_echoes_input(hosted):
    secret = "hunter2-hunter2-SECRET"
    cases = [
        (dict(content=f"username=asha&password={secret}",
              headers={"Content-Type": "application/x-www-form-urlencoded"}), 415),
        (dict(content=json.dumps({"username": "asha", "password": secret}), headers={"Content-Type": "text/plain"}),
         415),
        (dict(content="{not json " + secret, headers={"Content-Type": "application/json"}), 400),
        (dict(json_body=["asha", secret]), 400),
        (dict(json_body={"username": "asha", "password": secret, "admin": True}), 400),
        (dict(json_body={"username": "asha"}), 400),
        (dict(json_body={"username": "asha", "password": secret + "x" * 5000}), 413),
        (dict(content=json.dumps({"username": "asha", "password": secret}),
              headers={"Content-Type": "application/json", "Content-Length": "999999"}), 413),
    ]
    for kw, status in cases:
        r = call(hosted, "POST", "/auth/login", **kw)
        assert r.status_code == status, (kw, r.status_code)
        assert secret not in r.text and "asha" not in r.text and "set-cookie" not in r.headers
        assert r.headers["cache-control"] == "no-store"


def test_failed_logins_are_generic_and_throttled(hosted):
    hosted.adm.set_status("meera", "suspended")
    bodies = set()
    for username, pw in (("nobody", PW), ("asha", "wrong passphrase here"), ("meera", PW)):
        r = call(hosted, "POST", "/auth/login", json_body={"username": username, "password": pw})
        assert r.status_code == 401 and "set-cookie" not in r.headers
        bodies.add(r.text)
    assert bodies == {json.dumps({"detail": auth.GENERIC_LOGIN_FAILURE}, separators=(",", ":"))}
    for _ in range(4):
        call(hosted, "POST", "/auth/login", json_body={"username": "asha", "password": "wrong passphrase here"})
    r = call(hosted, "POST", "/auth/login", json_body={"username": "asha", "password": PW})
    assert r.status_code == 429 and r.json() == {"detail": auth.THROTTLED}
    assert 0 < int(r.headers["retry-after"]) <= 15 * 60  # the cooldown is temporary and the reply says how long


def test_login_replaces_this_browsers_session_only(hosted):
    old, _ = login(hosted)
    other, _ = login(hosted)
    new, _ = login(hosted, headers={"Cookie": f"{auth.SESSION_COOKIE}={old}"})
    assert call(hosted, "GET", "/auth/session", token=old).status_code == 401
    assert call(hosted, "GET", "/auth/session", token=other).status_code == 200
    assert call(hosted, "GET", "/auth/session", token=new).status_code == 200


# ================================================================ session, logout, selection
def test_session_view_needs_a_valid_session_and_carries_the_csrf_token(hosted):
    token, body = login(hosted, "ravi")
    r = call(hosted, "GET", "/auth/session", token=token)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    view = r.json()
    assert view["csrf_token"] == body["csrf_token"] and view["selected_workspace_id"] is None
    assert [(m["workspace_id"], m["role"]) for m in view["memberships"]] == [("wsA", "member"), ("wsB", "owner")]
    for bad in (None, auth.new_session_token(), "garbage"):
        r = call(hosted, "GET", "/auth/session", token=bad)
        assert r.status_code == 401 and r.json() == {"detail": wc.AUTH_REQUIRED}
    r = call(hosted, "GET", "/auth/session",
             headers={"Cookie": f"{auth.SESSION_COOKIE}={token}; {auth.SESSION_COOKIE}={token}"})
    assert r.status_code == 400 and r.json() == {"detail": wc.AMBIGUOUS_REQUEST}


def test_logout_needs_origin_and_csrf_then_revokes_and_clears(hosted):
    token, body = login(hosted)
    for kw in (dict(csrf=None), dict(csrf="x" * 43), dict(origin=None), dict(origin="https://evil.example")):
        r = call(hosted, "POST", "/auth/logout", token=token, **({"csrf": body["csrf_token"]} | kw))
        assert r.status_code == 403 and r.json() == {"detail": wc.REQUEST_REFUSED}
    assert call(hosted, "GET", "/auth/session", token=token).status_code == 200  # nothing was revoked
    r = call(hosted, "POST", "/auth/logout", token=token, csrf=body["csrf_token"])
    assert r.status_code == 200 and r.headers["set-cookie"].startswith("__Host-udyog_session=; Max-Age=0; Path=/")
    assert call(hosted, "GET", "/auth/session", token=token).status_code == 401
    assert call(hosted, "POST", "/auth/logout", token=token, csrf=body["csrf_token"]).status_code == 401


def test_workspace_selection_is_server_side_csrf_protected_and_membership_checked(hosted):
    token, body = login(hosted, "ravi")
    csrf = body["csrf_token"]
    assert call(hosted, "POST", "/auth/workspace", token=token, json_body={"workspace_id": "wsB"}).status_code == 403
    for target, status in (("wsZ", 403), ("../wsA", 403), (None, 403), (7, 403)):
        r = call(hosted, "POST", "/auth/workspace", token=token, csrf=csrf, json_body={"workspace_id": target})
        assert r.status_code == status and r.json() == {"detail": wc.ACCESS_REFUSED}
    r = call(hosted, "POST", "/auth/workspace", token=token, csrf=csrf, json_body={"workspace_id": "wsB"})
    assert r.status_code == 200 and r.json()["selected_workspace_id"] == "wsB"
    assert call(hosted, "POST", "/auth/workspace", token=token, csrf=csrf,
                json_body={"workspace_id": "wsB", "schema": "ws_aaaaaaaaaaaaaaaa"}).status_code == 400
    meera, mb = login(hosted, "meera")
    r = call(hosted, "POST", "/auth/workspace", token=meera, csrf=mb["csrf_token"], json_body={"workspace_id": "wsA"})
    assert r.status_code == 403  # trial member asking for a business workspace


# ================================================================ workspace routes
def test_member_cannot_read_owner_pricing_or_trace_payloads(hosted):
    hosted.a.save_recipe(Recipe(product="bracket A", material="MS angle", kg_per_piece="0.8",
                                conversion_cost_per_piece="32"))
    hosted.a.save_result(EnquiryResult(
        enquiry_id="enq_same", expected_cost="99", worst_cost="101", breakdown=[], walk_away="119",
        price_points=[{"name": "floor", "price": "119", "profit_per_piece": "18", "margin_pct": "0.15", "light": "amber"},
                      {"name": "suggested", "price": "127", "profit_per_piece": "26", "margin_pct": "0.20", "light": "green"}]))
    hosted.a.save_run(AgentRun(id="run_price", event_id="ev_price", status="done", started_at=datetime(2026, 12, 1),
                               final_text="Owner floor is Rs 119"))
    hosted.a.add_step(AgentStep(run_id="run_price", idx=0, type="final", summary="Owner floor is Rs 119",
                                payload={"walk_away": "119"}, at=datetime(2026, 12, 1)))
    owner, _ = login(hosted, "asha")
    member, session = login(hosted, "ravi")
    assert call(hosted, "POST", "/auth/workspace", token=member, csrf=session["csrf_token"],
                json_body={"workspace_id": "wsA"}).status_code == 200
    result = call(hosted, "GET", "/enquiries/enq_same/result", token=member, workspace="wsA")
    assert result.status_code == 200
    assert "walk_away" not in result.json()
    assert [p["name"] for p in result.json()["price_points"]] == ["suggested", "stretch"]
    assert "walk_away" in call(hosted, "GET", "/enquiries/enq_same/result", token=owner, workspace="wsA").json()
    for path in ("/enquiries/enq_same/price?p=119", "/owner/outbox", "/settings", "/approvals", "/quotes"):
        assert call(hosted, "GET", path, token=member, workspace="wsA").status_code == 403, path
    runs = call(hosted, "GET", "/runs", token=member, workspace="wsA").json()
    assert "final_text" not in runs[0]
    assert call(hosted, "GET", "/runs/run_price/steps", token=member, workspace="wsA").json() == []
    assert call(hosted, "GET", "/runs/run_price/steps", token=owner, workspace="wsA").json()[0]["payload"]["walk_away"] == "119"


def test_workspace_routes_serve_only_the_selected_member_workspace(hosted):
    token, _ = login(hosted)  # asha: owner of wsA only (auto-selected)
    r = call(hosted, "GET", "/enquiries", token=token, workspace="wsA")
    assert r.status_code == 200 and r.json()[0]["product"] == "bracket A"
    assert r.headers["cache-control"] == "no-store" and "access-control-allow-origin" not in r.headers
    assert r.headers["x-content-type-options"] == "nosniff"
    assert call(hosted, "GET", "/settings", token=token, workspace="wsA").json()["owner_phone"].endswith(OWNER_A[-4:])
    for header, status in ((None, 409), ("wsB", 409), ("WSA", 409), (SCHEMA_A.name, 409), ("wsA,wsB", 409)):
        r = call(hosted, "GET", "/enquiries", token=token, workspace=header)
        assert r.status_code == status, header
    assert call(hosted, "GET", "/enquiries", workspace="wsA").status_code == 401
    assert hosted.stores.calls == ["wsA", "wsA"]


def test_client_supplied_identity_never_selects_or_proves_anything(hosted):
    token, _ = login(hosted)  # asha (wsA only) cannot reach wsB by any client-side means
    path = "/enquiries?workspace_id=wsB&schema=ws_bbbbbbbbbbbbbbbb"
    cookie = (b"cookie", f"{auth.SESSION_COOKIE}={token}".encode())
    raw_attempts = [  # (headers, expected status): exact header lists, duplicates included
        ([cookie, (b"x-udyog-workspace", b"wsB")], 409),
        # the test client may fold a repeated header into "wsA, wsB" (409); sent as two lines it is 400 (the header
        # layer's AmbiguousRequest, unit-tested in test_auth.py). Either way: refused.
        ([cookie, (b"x-udyog-workspace", b"wsA"), (b"x-udyog-workspace", b"wsB")], (400, 409)),
        ([cookie, (b"x-udyog-workspace", b"wsB"), (b"x-workspace-id", b"wsB"), (b"x-forwarded-for", b"10.0.0.1")],
         409),
        ([cookie, (b"x-udyog-workspace", b"wsA"), (b"authorization", b"Bearer token-b")], 200),  # asha's own A
        ([(b"authorization", b"Bearer token-b"), (b"x-udyog-workspace", b"wsB")], 401),  # bearer is not a login
    ]
    for headers, status in raw_attempts:
        hosted.client.cookies.clear()
        r = hosted.client.get(path, headers=httpx.Headers(headers))
        assert r.status_code in (status if isinstance(status, tuple) else (status,)), headers
        assert "bracket B" not in r.text
    assert "wsB" not in hosted.stores.calls and hosted.stores.calls == ["wsA"]


def test_switching_workspace_in_another_tab_refuses_stale_requests_instead_of_switching_data(hosted):
    token, body = login(hosted, "ravi")
    csrf = body["csrf_token"]
    call(hosted, "POST", "/auth/workspace", token=token, csrf=csrf, json_body={"workspace_id": "wsA"})
    assert call(hosted, "GET", "/enquiries", token=token, workspace="wsA").json()[0]["product"] == "bracket A"
    call(hosted, "POST", "/auth/workspace", token=token, csrf=csrf, json_body={"workspace_id": "wsB"})  # tab 2
    r = call(hosted, "GET", "/enquiries", token=token, workspace="wsA")  # tab 1, stale
    assert r.status_code == 409 and r.json() == {"detail": wc.SELECTION_CONFLICT} and "bracket" not in r.text
    assert call(hosted, "GET", "/enquiries", token=token, workspace="wsB").json()[0]["product"] == "bracket B"


def test_membership_removal_and_suspension_take_effect_on_the_next_request(hosted):
    token, _ = login(hosted)
    assert call(hosted, "GET", "/runs", token=token, workspace="wsA").status_code == 200
    hosted.adm.remove_membership("asha", "wsA")
    r = call(hosted, "GET", "/runs", token=token, workspace="wsA")
    assert r.status_code == 403 and r.json() == {"detail": wc.ACCESS_REFUSED}
    assert call(hosted, "GET", "/auth/session", token=token).json()["memberships"] == []
    hosted.adm.set_status("asha", "suspended")
    assert call(hosted, "GET", "/auth/session", token=token).status_code == 401


def test_sessions_expire_server_side(hosted):
    token, _ = login(hosted)
    hosted.clock.advance(hours=8, seconds=1)
    assert call(hosted, "GET", "/enquiries", token=token, workspace="wsA").status_code == 401


# ================================================================ deny by default
def test_authentication_opens_no_other_route(hosted, monkeypatch):
    monkeypatch.setattr(deps, "run_agent", lambda *a, **kw: pytest.fail("agent ran"))
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **kw: pytest.fail("provider called"))
    token, body = login(hosted)  # an OWNER with a valid session, Origin and CSRF
    sec = dict(token=token, csrf=body["csrf_token"], workspace="wsA")
    refused = 0
    for method, sample, template in _route_samples():
        if wc.route_access(method, sample) is not None:
            continue
        r = call(hosted, method, sample, json_body={}, **sec)
        assert r.status_code == 403 and r.json() == {"detail": wc.NOT_IN_HOSTED}, (method, template)
        refused += 1
    assert refused >= 20
    # PUT /settings is an admitted hosted DECIDE route (audited in test_workspace_context), so it is not
    # in this refused list; it was failing on the base commit before this change.
    for method, path in (("GET", "/docs"), ("GET", "/openapi.json"), ("GET", "/redoc"), ("OPTIONS", "/enquiries"),
                         ("POST", "/approvals/appr_1/decide"), ("POST", "/simulate/button"),
                         ("DELETE", "/auth/session"), ("GET", "/auth/login"), ("GET", "/auth/session/")):
        r = call(hosted, method, path, json_body={}, **sec,
                 headers={"Access-Control-Request-Method": "GET"} if method == "OPTIONS" else None)
        assert r.status_code == 403 and "access-control-allow-origin" not in r.headers, (method, path)
    assert hosted.stores.calls == []  # no refused route ever resolved a workspace store


def test_capabilities_come_from_the_membership_role(tmp_path, monkeypatch):
    """A policy demanding DECIDE refuses a member and admits an owner of the same workspace (probe route: no real
    hosted route needs more than READ in 5.4)."""
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    control, admin = control_engines(tmp_path)
    try:
        hasher, clock = auth.CredentialHasher(), Clock()
        adm, ctl = cp.ControlAdmin(admin, clock=clock), cp.ControlPlane(control)
        adm.register_workspace("wsA", SCHEMA_A, kind="business")
        for name, role in (("owner1", "owner"), ("member1", "member")):
            adm.create_user(auth.new_user_id(), name, hasher.hash(auth.check_new_password(PW, name)))
            adm.add_membership(name, "wsA", role)
        sa = auth.SessionAuth(ctl, origins=auth.OriginPolicy([ORIGIN]), hasher=hasher, clock=clock)
        app = FastAPI()
        app.add_middleware(wc.WorkspaceContextMiddleware, routes=wc.compile_routes([
            ("GET", r"/probe/decide", wc.RouteAccess(wc.WORKSPACE, wc.DECIDE)),
            ("GET", r"/probe/read", wc.WORKSPACE_READ)]))
        wc.register_error_handlers(app)
        seen = []

        @app.get("/probe/{what}")
        def probe(what: str):
            seen.append((wc.require_principal().role, wc.require_scope().principal.username))
            return {"ok": True}
        rt = wc.HostedRuntime(membership=sa, authenticator=sa, directory=cp.ControlPlaneDirectory(ctl),
                              stores=MemoryStores({"wsA": object()}))
        wc.activate_hosted(app, rt)
        c = TestClient(app, base_url=ORIGIN)
        tokens = {n: sa.login(n, PW).token for n in ("owner1", "member1")}
        for name, path, status in (("owner1", "/probe/decide", 200), ("member1", "/probe/decide", 403),
                                   ("member1", "/probe/read", 200)):
            c.cookies.clear()
            r = c.get(path, headers={"Cookie": f"{auth.SESSION_COOKIE}={tokens[name]}", "X-Udyog-Workspace": "wsA"})
            assert r.status_code == status, (name, path)
        assert seen == [("owner", "owner1"), ("member", "member1")]
        assert wc.current_principal() is None and wc.current_scope() is None
        wc.deactivate_hosted(app)
        rt.close()
    finally:
        control.dispose()
        admin.dispose()


def test_a_route_cannot_make_a_hosted_response_cacheable(monkeypatch):
    """5.4f: the hosted boundary REPLACES any Cache-Control / X-Content-Type-Options a route sets (a conflicting policy
    from a future route, a library or an error path must never make account or tenant data cacheable)."""
    from fastapi.responses import JSONResponse
    monkeypatch.setenv(wc.MODE_ENV, "hosted")
    monkeypatch.setattr(wc, "HOSTED_ACTIVATION_ENABLED", True)
    app = FastAPI()
    app.add_middleware(wc.WorkspaceContextMiddleware, routes=wc.compile_routes([("GET", r"/probe", wc.PUBLIC_ACCESS)]))

    @app.get("/probe")
    def probe():
        r = JSONResponse({"ok": True}, headers={"Cache-Control": "public, max-age=31536000",
                                                "X-Content-Type-Options": "off"})
        r.headers.append("cache-control", "immutable")
        return r
    rt = wc.HostedRuntime(membership=TokenMembership({}), directory=DictDirectory({}), stores=MemoryStores({}))
    wc.activate_hosted(app, rt)
    try:
        r = TestClient(app, base_url=ORIGIN).get("/probe")
        assert r.status_code == 200
        assert r.headers.get_list("cache-control") == ["no-store"]
        assert r.headers.get_list("x-content-type-options") == ["nosniff"]
    finally:
        wc.deactivate_hosted(app)
        rt.close()


def test_auth_routes_are_404_in_local_mode():
    with TestClient(main.app) as c:
        for method, path in (("POST", "/auth/login"), ("POST", "/auth/logout"), ("GET", "/auth/session"),
                             ("POST", "/auth/workspace")):
            assert c.request(method, path, json={"username": "asha", "password": PW}).status_code == 404
        assert c.get("/health").status_code == 200  # local mode is unchanged


def test_a_runtime_without_an_authenticator_refuses_authentication(hosted):
    wc.deactivate_hosted(main.app)
    bare = wc.HostedRuntime(membership=hosted.auth, directory=cp.ControlPlaneDirectory(hosted.cp),
                            stores=hosted.stores)
    wc.activate_hosted(main.app, bare)
    try:
        assert call(hosted, "POST", "/auth/login", json_body={"username": "asha", "password": PW}).status_code == 503
        assert call(hosted, "GET", "/auth/session", token=auth.new_session_token()).status_code == 401
    finally:
        wc.deactivate_hosted(main.app)
        wc.activate_hosted(main.app, hosted.runtime)


# ================================================================ shutdown and cancellation
def test_shutdown_never_closes_the_engines_while_a_login_is_hashing(hosted):
    entered, release = threading.Event(), threading.Event()

    def gate():
        entered.set()
        release.wait(10)
    hosted.hasher.gate = gate
    result = {}
    t = threading.Thread(target=lambda: result.setdefault("r", call(
        hosted, "POST", "/auth/login", json_body={"username": "asha", "password": PW})))
    t.start()
    assert entered.wait(10)
    assert hosted.runtime.in_flight() == 1
    assert hosted.runtime.close(timeout=0.2) is False and hosted.owner.closed == 0  # deferred, not disposed
    release.set()
    t.join(10)
    assert result["r"].status_code in (200, 503)
    assert hosted.runtime.close(timeout=5) is True and hosted.owner.closed == 1
    r = call(hosted, "POST", "/auth/login", json_body={"username": "asha", "password": PW})
    assert r.status_code == 503  # closed to new operations (or no longer active): never a half-closed engine


def test_a_cancelled_login_keeps_its_worker_counted_until_the_worker_finishes(hosted):
    entered, release = threading.Event(), threading.Event()

    def gate():
        entered.set()
        release.wait(10)
    hosted.hasher.gate = gate
    body = json.dumps({"username": "asha", "password": PW}).encode()
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "https",
             "path": "/auth/login", "raw_path": b"/auth/login", "query_string": b"", "root_path": "",
             "headers": [(b"host", b"app.example.test"), (b"origin", ORIGIN.encode()),
                         (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
             "client": ("203.0.113.9", 5000), "server": ("app.example.test", 443), "app": main.app}
    out = {}

    async def run():
        sent = []

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            sent.append(message)
        task = asyncio.create_task(main.app(scope, receive, send))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        task.cancel()  # a NATIVE cancellation: the awaiting coroutine unwinds, the worker keeps running
        try:
            await task
        except asyncio.CancelledError:
            out["cancelled"] = True
        out["in_flight_after_cancel"] = hosted.runtime.in_flight()
        out["closed_while_running"] = hosted.runtime.close(timeout=0.1)
    asyncio.run(run())
    assert out == {"cancelled": True, "in_flight_after_cancel": 1, "closed_while_running": False}
    assert hosted.owner.closed == 0
    release.set()
    assert hosted.runtime.drain(10) == 0
    assert hosted.runtime.close(timeout=5) is True and hosted.owner.closed == 1


def _raw(headers: list, method="GET", path="/enquiries") -> tuple[int, bytes]:
    """One request through the real ASGI app with EXACTLY these header lines (nothing folded or deduplicated)."""
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "https",
             "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
             "headers": [(b"host", b"app.example.test")] + headers, "client": ("203.0.113.9", 5000),
             "server": ("app.example.test", 443), "app": main.app}
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)
    asyncio.run(main.app(scope, receive, send))
    return sent[0]["status"], b"".join(m.get("body", b"") for m in sent[1:])


def test_duplicate_security_headers_are_refused_as_ambiguous(hosted):
    token, body = login(hosted)
    cookie = (b"cookie", f"{auth.SESSION_COOKIE}={token}".encode())
    assert _raw([cookie, (b"x-udyog-workspace", b"wsA")])[0] == 200
    for headers, method, path in (
            ([cookie, (b"x-udyog-workspace", b"wsA"), (b"x-udyog-workspace", b"wsA")], "GET", "/enquiries"),
            ([cookie, cookie, (b"x-udyog-workspace", b"wsA")], "GET", "/enquiries"),
            ([cookie, (b"origin", ORIGIN.encode()), (b"origin", ORIGIN.encode()),
              (b"x-csrf-token", body["csrf_token"].encode())], "POST", "/auth/logout"),
            ([cookie, (b"origin", ORIGIN.encode()), (b"x-csrf-token", body["csrf_token"].encode()),
              (b"x-csrf-token", body["csrf_token"].encode())], "POST", "/auth/logout")):
        status, payload = _raw(headers, method, path)
        assert status == 400 and json.loads(payload) == {"detail": wc.AMBIGUOUS_REQUEST}, (method, path)
    assert call(hosted, "GET", "/auth/session", token=token).status_code == 200  # nothing was logged out


def test_request_scopes_end_with_the_request(hosted):
    token, _ = login(hosted)
    assert call(hosted, "GET", "/auth/session", token=token).status_code == 200
    assert call(hosted, "GET", "/rates", token=token, workspace="wsA").status_code == 200
    assert wc.current_principal() is None and wc.current_scope() is None and hosted.runtime.in_flight() == 0
