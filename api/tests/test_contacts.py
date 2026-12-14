"""Offline hosted contact API, SQLite persistence, authorization and recipient boundary (Batch 5.6)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

from api import contact_management as cm
from api import workspace_context as wc
from api.store_sql import SqlStore, hosted_metadata
from api.tests.test_auth_http import call, hosted, login  # noqa: F401 - hosted is a fixture
from api.tests.test_workspace_context import SCHEMA_A, SCHEMA_B
from shared.models import Enquiry


@pytest.fixture
def contacts(hosted, tmp_path, monkeypatch):
    """Only the SQL repository's hosted-store guard is bypassed for SQLite. Routing, auth and SQL are real;
    the genuine restricted-role PostgreSQL suite covers the mapped workspace store."""
    a = SqlStore(f"sqlite:///{tmp_path / 'a.db'}")
    b = SqlStore(f"sqlite:///{tmp_path / 'b.db'}")
    for s in (a, b):  # 5.7: a hosted workspace always has the hosted-only tables too (workspace schema version 2)
        hosted_metadata.create_all(s.engine)
    hosted.stores.stores.update(wsA=a, wsB=b)
    monkeypatch.setattr(cm, "_hosted_store", lambda store: store)
    try:
        yield hosted
    finally:
        a.close()
        b.close()


def _owner(h, user="asha"):
    token, data = login(h, user)
    selected = data["selected_workspace_id"]
    if selected is None:
        selected = "wsA"
        assert call(h, "POST", "/auth/workspace", token=token, csrf=data["csrf_token"],
                    json_body={"workspace_id": selected}).status_code == 200
    return dict(token=token, csrf=data["csrf_token"], workspace=selected)


def _call(h, method, path, who, body=None, **kw):
    opts = dict(token=who["token"], csrf=who["csrf"], workspace=who["workspace"], json_body=body)
    opts.update(kw)
    return call(h, method, path, **opts)


def test_create_read_update_and_reopen_preserve_stable_id_and_canonical_phone(contacts, tmp_path):
    h, who = contacts, _owner(contacts)
    r = _call(h, "POST", "/contacts", who,
              {"name": "  River Steel  ", "type": "supplier", "phone": "098123 45678", "region": "IN"})
    assert r.status_code == 201, r.text
    first = r.json()
    assert first["phone"] == "919812345678" and first["name"] == "River Steel"
    assert first["identity_verified"] is False and first["consent_recorded"] is False
    pid = first["id"]
    assert _call(h, "GET", f"/contacts/{pid}", who).json() == first
    assert [p["id"] for p in _call(h, "GET", "/contacts", who).json()] == [pid]
    r = _call(h, "PATCH", f"/contacts/{pid}", who,
              {"expected_revision": first["revision"], "phone": "+91 98123-45678", "name": "River Steel Ltd"})
    assert r.status_code == 200 and r.json()["id"] == pid and r.json()["phone"] == first["phone"]
    assert r.json()["revision"] != first["revision"]
    assert _call(h, "PATCH", f"/contacts/{pid}", who,
                 {"expected_revision": first["revision"], "name": "stale"}).status_code == 409
    reopened = SqlStore(f"sqlite:///{tmp_path / 'a.db'}")
    try:
        assert reopened.get_party(pid).name == "River Steel Ltd"
        assert reopened.get_party(pid).phone == "919812345678"
    finally:
        reopened.close()


def test_missing_phone_is_null_and_historical_references_survive_update(contacts):
    h, who = contacts, _owner(contacts)
    first = _call(h, "POST", "/contacts", who, {"name": "Buyer A", "type": "buyer"}).json()
    assert first["phone"] is None
    pid = first["id"]
    h.stores.stores["wsA"].add_enquiry(Enquiry(id="enq_history", buyer_id=pid, product="bracket", qty=1,
        place="Pune", freight_payer="buyer", created_at=datetime(2026, 12, 1)))
    changed = _call(h, "PATCH", f"/contacts/{pid}", who,
                    {"expected_revision": first["revision"], "phone": "+91 98123 45678"})
    assert changed.status_code == 200
    assert h.stores.stores["wsA"].get_enquiry("enq_history").buyer_id == pid
    cleared = _call(h, "PATCH", f"/contacts/{pid}", who,
                    {"expected_revision": changed.json()["revision"], "phone": None})
    assert cleared.status_code == 200 and cleared.json()["phone"] is None


def test_workspace_isolation_with_identical_party_ids(contacts):
    h, a = contacts, _owner(contacts)
    b = _owner(contacts, "ravi")
    # Ravi's selected workspace starts at wsA; switching requires his own CSRF-bound session.
    switch = _call(h, "POST", "/auth/workspace", b, {"workspace_id": "wsB"})
    assert switch.status_code == 200
    b["workspace"] = "wsB"
    one = _call(h, "POST", "/contacts", a, {"name": "Supplier A", "type": "supplier"}).json()
    two = _call(h, "POST", "/contacts", b, {"name": "Supplier B", "type": "supplier"}).json()
    assert one["id"] == two["id"]
    assert _call(h, "GET", f"/contacts/{one['id']}", a).json()["name"] == "Supplier A"
    assert _call(h, "GET", f"/contacts/{one['id']}", b).json()["name"] == "Supplier B"
    assert _call(h, "PATCH", f"/contacts/{one['id']}", a,
                 {"expected_revision": one["revision"], "name": "New A"}).status_code == 200
    assert _call(h, "GET", f"/contacts/{one['id']}", b).json()["name"] == "Supplier B"


def test_member_wrong_selection_removed_membership_and_lifecycle_are_refused(contacts):
    h, owner = contacts, _owner(contacts)
    member = _owner(contacts, "ravi")
    for method, path, body in (("GET", "/contacts", None), ("POST", "/contacts", {"name": "X", "type": "buyer"}),
                               ("PATCH", "/contacts/owner", {"phone": None})):
        assert _call(h, method, path, member, body).status_code == 403
    assert _call(h, "GET", "/contacts", owner, workspace="wsB").status_code == 409
    h.adm.remove_membership("asha", "wsA")
    assert _call(h, "GET", "/contacts", owner).status_code == 403
    h.adm.suspend_workspace("wsA")
    assert _call(h, "POST", "/contacts", owner, {"name": "X", "type": "buyer"}).status_code == 403
    h.adm.reactivate_workspace("wsA")
    assert _call(h, "GET", "/contacts", owner).status_code == 403  # membership did not return
    h.adm.retire_workspace("wsA")
    assert _call(h, "GET", "/contacts", owner).status_code == 403


def test_phone_input_body_origin_csrf_and_error_sanitization(contacts):
    h, who = contacts, _owner(contacts)
    for bad in ("+91 50000 00000", "+91 98123 4567X", "9" * 100):
        r = _call(h, "POST", "/contacts", who, {"name": "X", "type": "buyer", "phone": bad})
        assert r.status_code == 422 and bad not in r.text
    assert _call(h, "POST", "/contacts", who, {"name": "X", "type": "buyer", "phone": "9812345678"}).status_code == 422
    assert _call(h, "POST", "/contacts", who, {"name": "X", "type": "owner"}).status_code == 422
    assert _call(h, "POST", "/contacts", who, {"name": "X", "type": "buyer", "workspace_id": "wsB"}).status_code == 422
    assert _call(h, "POST", "/contacts", who, {"name": "X", "type": "buyer"}, origin="https://evil.test").status_code == 403
    assert call(h, "POST", "/contacts", token=who["token"], workspace="wsA",
                json_body={"name": "X", "type": "buyer"}).status_code == 403  # no CSRF
    assert _call(h, "POST", "/contacts", who, {"name": "x" * 3000, "type": "buyer"}).status_code == 413
    assert _call(h, "GET", "/contacts?limit=101", who).status_code == 422
    assert _call(h, "GET", "/contacts", who).json() == []


def test_concurrent_updates_are_compare_and_swap(contacts):
    h, who = contacts, _owner(contacts)
    first = _call(h, "POST", "/contacts", who, {"name": "One", "type": "buyer"}).json()
    store = h.stores.stores["wsA"]

    def attempt(name):
        try:
            cm.replace(store, first["id"], first["revision"], {"name": name})
            return "won"
        except cm.ContactConflict:
            return "stale"

    with ThreadPoolExecutor(max_workers=2) as pool:
        out = list(pool.map(attempt, ["Two", "Three"]))
    assert sorted(out) == ["stale", "won"]
    assert store.get_party(first["id"]).name in ("Two", "Three")


def test_owner_contact_is_workspace_specific_and_trial_cannot_set_one(contacts, monkeypatch):
    h, who = contacts, _owner(contacts)
    monkeypatch.setenv("OWNER_PHONE", "919999999999")
    changed = _call(h, "PATCH", "/contacts/owner", who, {"phone": "098123 45678", "region": "IN"})
    assert changed.status_code == 200, changed.text
    assert changed.json()["phone"] == "919812345678"
    assert _call(h, "GET", "/contacts/owner", who).json()["phone"] == "919812345678"
    trial = _owner(h, "ravi")
    assert _call(h, "POST", "/auth/workspace", trial, {"workspace_id": "wsB"}).status_code == 200
    trial["workspace"] = "wsB"
    assert _call(h, "PATCH", "/contacts/owner", trial, {"phone": "+91 98123 45678"}).status_code == 403
    assert _call(h, "GET", "/contacts/owner", trial).json()["fictional_trial"] is True


def test_recipient_resolution_never_uses_trial_or_global_owner(contacts, monkeypatch):
    h, who = contacts, _owner(contacts)
    monkeypatch.setenv("OWNER_PHONE", "919812345678")
    created = _call(h, "POST", "/contacts", who,
                    {"name": "Supplier", "type": "supplier", "phone": "+91 98123 45678"}).json()
    scope = wc.WorkspaceScope("wsA", SCHEMA_A, h.stores.stores["wsA"], wc.WorkspaceConfig(),
                              wc.Principal("u", "owner", "wsA", wc.OWNER), "business")
    address = cm.resolve_contact_address(scope, created["id"])
    assert address.whatsapp_id == "919812345678" and not address.identity_verified and not address.consent_recorded
    assert address.workspace_id == "wsA"
    with pytest.raises(cm.ContactMissing):
        cm.resolve_contact_address(scope, "missing")
    owner_number = wc.WorkspaceScope("wsA", SCHEMA_A, h.stores.stores["wsA"],
                                     wc.WorkspaceConfig(owner_phone="919812345678"),
                                     wc.Principal("u", "owner", "wsA", wc.OWNER), "business")
    with pytest.raises(cm.ContactMissing):
        cm.resolve_contact_address(owner_number, created["id"])
    member_scope = wc.WorkspaceScope("wsA", SCHEMA_A, h.stores.stores["wsA"], wc.WorkspaceConfig(),
                                     wc.Principal("u", "member", "wsA", wc.MEMBER), "business")
    with pytest.raises(cm.ContactMissing):
        cm.resolve_contact_address(member_scope, created["id"])
    from sqlalchemy import update
    from api.store_sql import parties
    with h.stores.stores["wsA"]._write() as conn:  # noqa: SLF001 - damaged stored phone negative control
        conn.execute(update(parties).where(parties.c.id == created["id"]).values(phone="000000000101"))
    with pytest.raises(cm.ContactMissing):
        cm.resolve_contact_address(scope, created["id"])
    scope.close()
    with pytest.raises(cm.ContactMissing):
        cm.resolve_contact_address(scope, created["id"])
    trial = wc.WorkspaceScope("wsB", SCHEMA_B, h.stores.stores["wsB"], wc.WorkspaceConfig(),
                              wc.Principal("u", "owner", "wsB", wc.OWNER), "trial")
    with pytest.raises(cm.ContactMissing):
        cm.resolve_contact_address(trial, created["id"])


def test_local_contact_routes_stay_unavailable_and_existing_party_view_is_redacted(monkeypatch):
    from fastapi.testclient import TestClient
    from api import main
    monkeypatch.delenv(wc.MODE_ENV, raising=False)
    client = TestClient(main.app)
    assert client.get("/contacts").status_code == 404
    assert client.post("/contacts", json={"name": "X", "type": "buyer"}).status_code == 404
    assert all("phone" not in p for p in client.get("/parties").json())
