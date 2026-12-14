"""Batch 5.6 genuine restricted-role PostgreSQL/PgBouncer contact acceptance on the dedicated auth harness."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

import api.control_plane as cp
from api import contact_management as cm
from api.store_sql import SqlStore, WorkspaceSchema
from api.tests import auth_pg_env as ae
from api.tests.test_lifecycle_pg import (ORIGIN, PW, _call, _client, _guarded, _hosted, _module_isolation,
                                          _signup_and_login, adopt_all, directory, env, mode, ready)  # noqa: F401

pytestmark = pytest.mark.skipif(not ae.requested(), reason="opt-in: dedicated authentication PostgreSQL environment")


def test_contacts_persist_and_isolate_identical_ids_with_real_roles(env, mode, monkeypatch):
    with _hosted(env, mode, monkeypatch) as (_runtime, app):
        c = _client(app)
        _a, wa, ta, ca = _signup_and_login(c, "business", business={"unit_name": "Business A"})
        _b, wb, tb, cb = _signup_and_login(c, "business", business={"unit_name": "Business B"})
        ra = _call(c, "POST", "/contacts", token=ta, csrf=ca, workspace=wa,
                   json_body={"name": "Supplier A", "type": "supplier", "phone": "+91 98123 45678"})
        rb = _call(c, "POST", "/contacts", token=tb, csrf=cb, workspace=wb,
                   json_body={"name": "Supplier B", "type": "supplier", "phone": "098123 45678", "region": "IN"})
        assert ra.status_code == rb.status_code == 201, (ra.text, rb.text)
        a, b = ra.json(), rb.json()
        assert a["id"] == b["id"] and a["phone"] == b["phone"] == "919812345678"
        assert [p["id"] for p in _call(c, "GET", "/contacts?limit=1&offset=0", token=ta,
                                         workspace=wa).json()] == [a["id"]]
        assert _call(c, "GET", f"/contacts/{a['id']}", token=ta, workspace=wa).json()["name"] == "Supplier A"
        assert _call(c, "GET", f"/contacts/{a['id']}", token=tb, workspace=wb).json()["name"] == "Supplier B"
        changed = _call(c, "PATCH", f"/contacts/{a['id']}", token=ta, csrf=ca, workspace=wa,
                        json_body={"expected_revision": a["revision"], "name": "Updated A"})
        assert changed.status_code == 200 and changed.json()["id"] == a["id"]
        assert _call(c, "GET", f"/contacts/{b['id']}", token=tb, workspace=wb).json()["name"] == "Supplier B"
    # Runtime engines were disposed; a new direct restricted login still sees the committed row.
    with env.engine("runtime").connect() as conn:
        schema = directory(env, wa).schema_name
        assert conn.execute(text(f'SELECT name FROM "{schema}".parties WHERE id = :id'), {"id": a["id"]}).scalar() == "Updated A"
    adopt_all(env)


def test_owner_contact_update_is_scoped_and_trial_cannot_become_a_real_owner(env, mode, monkeypatch):
    with _hosted(env, mode, monkeypatch) as (_runtime, app):
        c = _client(app)
        _a, wa, ta, ca = _signup_and_login(c, "business", business={"unit_name": "Business A"})
        _t, wt, tt, ct = _signup_and_login(c, "trial")
        r = _call(c, "PATCH", "/contacts/owner", token=ta, csrf=ca, workspace=wa,
                  json_body={"phone": "+91 98123 45678"})
        assert r.status_code == 200 and r.json()["phone"] == "919812345678"
        assert _call(c, "GET", "/contacts/owner", token=ta, workspace=wa).json()["phone"] == "919812345678"
        assert directory(env, wa).owner_phone == "919812345678" and directory(env, wt).owner_phone == ""
        assert _call(c, "PATCH", "/contacts/owner", token=tt, csrf=ct, workspace=wt,
                     json_body={"phone": "+91 98123 45678"}).status_code == 403
        assert _call(c, "POST", "/contacts", token=tt, csrf=ct, workspace=wt,
                     json_body={"name": "Fictional", "type": "buyer", "phone": "+91 98123 45678"}).status_code == 201
        assert _call(c, "GET", "/contacts", token=tt, workspace=wt).json()[-1]["fictional_trial"] is True
    adopt_all(env)


def test_control_role_can_change_only_owner_contact_columns(env):
    ready(env)
    assert cp.check_control_role(env.engine("control")) == ()
    with env.engine("control").connect() as conn:
        with pytest.raises(Exception) as exc:
            conn.execute(text("UPDATE udyog_control.workspaces SET state = 'deleted' WHERE false"))
        assert getattr(getattr(exc.value, "orig", None), "sqlstate", "") == "42501"


def test_concurrent_contact_compare_and_swap_on_genuine_postgresql(env, monkeypatch):
    with _hosted(env, "direct", monkeypatch) as (runtime, app):
        c = _client(app)
        _a, wid, token, csrf = _signup_and_login(c, "business", business={"unit_name": "Business A"})
        first = _call(c, "POST", "/contacts", token=token, csrf=csrf, workspace=wid,
                      json_body={"name": "First", "type": "buyer"}).json()
        row = directory(env, wid)
        store = SqlStore.for_workspace(runtime._owner.runtime, WorkspaceSchema(row.schema_name))  # noqa: SLF001

        def attempt(name):
            try:
                cm.replace(store, first["id"], first["revision"], {"name": name})
                return "won"
            except cm.ContactConflict:
                return "stale"

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(attempt, ("Second", "Third"))) == ["stale", "won"]
        assert store.get_party(first["id"]).name in ("Second", "Third")
    adopt_all(env)
