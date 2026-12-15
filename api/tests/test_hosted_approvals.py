"""Batch 5.7: hosted owner approvals, recipient permission and manual WhatsApp delivery. OFFLINE. OWNER: Tarang.

System under test (production code, no monkeypatched fence): api.hosted_approvals + api.consequential.owner_fence on a
real control plane (SQLite) and a schema-mapped workspace store (api/tests/hosted_fixtures.py). Only the business
guardrail verdict (api.approvals._refusal) is controlled, and the tests assert it runs on the decision's own
transaction. Row-lock races on PostgreSQL/PgBouncer: api/tests/test_hosted_pg.py.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, update

from api import approvals, contact_management as cm, hosted_approvals as ha, whatsapp
from api import workspace_context as wc
from api.consequential import ConsequentialRefused
from api.store_sql import (SqlStore, approval_deliveries, hosted_approval_bindings, hosted_audit,
                           hosted_contact_permissions, metadata, parties)
from api.tests.hosted_fixtures import Desk, SUPPLIER_PHONE
from shared.models import ApprovalRequest, ApprovalStatus, DeliveryStatus


class Guardrails:
    """Controls ONLY the existing guardrail verdict and records which store it ran on."""

    def __init__(self):
        self.verdict, self.stores = None, []

    def __call__(self, store, pending):
        self.stores.append(store)
        return self.verdict


@pytest.fixture
def desk(tmp_path, monkeypatch):
    d = Desk(tmp_path)
    d.party = d.add_party()
    d.approval = ApprovalRequest(id="appr_1", run_id="run_1", action="request_rates",
                                 args={"material": "MS angle", "qty_hint": None},
                                 preview_text="Please send your rate for MS angle", to_party_id=d.party.id,
                                 created_at=datetime.now(timezone.utc))
    d.store.add_approval(d.approval)
    d.guard = Guardrails()
    monkeypatch.setattr(approvals, "_refusal", d.guard)
    yield d
    d.close()


def _attest(d, attest=True, scope=None):
    party = d.store.get_party(d.party.id)
    return ha.set_permission(scope or d.scope(), d.cp, party.id, attest=attest, expected_revision=cm.revision(party),
                             clock=d.clock)


def _count(d, table, **where):
    with d.store._read() as c:  # noqa: SLF001
        q = select(func.count()).select_from(table)
        for k, v in where.items():
            q = q.where(table.c[k] == v)
        return c.execute(q).scalar_one()


def _events(d, subject):
    return [e["event"] for e in ha.audit_trail(d.scope(), subject)][::-1]


# ================================================================ the complete manual workflow
def test_attest_review_decide_link_and_confirm_is_durable_bound_and_never_sends(desk):
    d, log_before = desk, whatsapp.transport_log()
    _attest(d)
    review = ha.review(d.scope(), d.approval.id)
    assert review["can_approve"] and review["recipient"]["phone"] == SUPPLIER_PHONE and review["recipient_permission"]
    decided = ha.decide(d.scope(), d.cp, d.approval.id, approved=True, expected_review=review["review_revision"],
                        clock=d.clock)
    assert decided == {"ok": True, "status": "approved", "delivery_status": "awaiting_manual_send",
                       "sent_verified": False}
    assert d.guard.stores and all(type(s) is ha._InTransactionStore for s in d.guard.stores)  # on the decision's txn
    a = d.store.get_approval(d.approval.id)
    assert a.status == ApprovalStatus.approved and a.decided_by == "usr_" + "1" * 32
    assert a.delivery_status == DeliveryStatus.awaiting_manual_send
    with pytest.raises(ha.HostedApprovalRefused) as e:  # no duplicate decision, no second authorization
        ha.decide(d.scope(), d.cp, d.approval.id, approved=True, expected_review=review["review_revision"],
                  clock=d.clock)
    assert e.value.status == 409 and _count(d, hosted_approval_bindings) == 1
    with pytest.raises(ha.HostedApprovalRefused):  # the owner must open the link before reporting a send
        ha.owner_confirmed_sent(d.scope(), d.cp, d.approval.id, clock=d.clock)
    link = ha.whatsapp_link(d.scope(), d.cp, d.approval.id, clock=d.clock)
    assert link["url"].startswith(f"https://wa.me/{SUPPLIER_PHONE}?text=Please%20send") and not link["sent_verified"]
    assert link["recipient"]["phone_masked"] == "******5678"
    assert d.store.get_approval(d.approval.id).delivery_status == DeliveryStatus.awaiting_manual_send  # link != sent
    sent = ha.owner_confirmed_sent(d.scope(), d.cp, d.approval.id, clock=d.clock)
    assert sent["delivery_status"] == "owner_confirmed_sent" and sent["sent_verified"] is False
    assert ha.owner_confirmed_sent(d.scope(), d.cp, d.approval.id, clock=d.clock)["repeated"] is True  # idempotent
    assert d.store.get_approval(d.approval.id).delivery_status == DeliveryStatus.owner_confirmed_sent
    with pytest.raises(ha.HostedApprovalRefused):
        ha.whatsapp_link(d.scope(), d.cp, d.approval.id, clock=d.clock)
    assert _events(d, d.approval.id) == ["approval_approved", "manual_link_issued", "owner_confirmed_sent"]
    assert _events(d, d.party.id) == ["permission_attested"]
    assert whatsapp.transport_log() == log_before  # nothing was sent, ever


def test_a_valid_number_is_never_consent_and_review_is_read_only(desk):
    d = desk
    before = {t.name: _count(d, t) for t in (hosted_contact_permissions, hosted_approval_bindings, hosted_audit,
                                             approval_deliveries)}
    review = ha.review(d.scope(), d.approval.id)
    assert not review["can_approve"] and review["refusal"] == "recipient permission required"
    assert review["review_revision"] is None and review["recipient"]["phone"] == SUPPLIER_PHONE
    with pytest.raises(ha.HostedApprovalRefused) as e:
        ha.decide(d.scope(), d.cp, d.approval.id, approved=True, expected_review="0" * 64, clock=d.clock)
    assert e.value.status == 409 and e.value.message == "recipient permission required"
    assert {t.name: _count(d, t) for t in (hosted_contact_permissions, hosted_approval_bindings, hosted_audit,
                                           approval_deliveries)} == before
    assert d.store.get_approval(d.approval.id).status == ApprovalStatus.pending


def test_a_decision_needs_the_exact_revision_the_owner_reviewed(desk):
    d = desk
    _attest(d)
    digest = ha.review(d.scope(), d.approval.id)["review_revision"]
    with d.store._write() as c:  # noqa: SLF001 - the message text changes after the review
        c.execute(update(metadata.tables["approvals"]).where(metadata.tables["approvals"].c.id == d.approval.id)
                  .values(preview_text="Please send your rate (changed)"))
    with pytest.raises(ha.HostedApprovalRefused) as e:
        ha.decide(d.scope(), d.cp, d.approval.id, approved=True, expected_review=digest, clock=d.clock)
    assert e.value.message == "approval changed; review again"
    fresh = ha.review(d.scope(), d.approval.id)["review_revision"]
    assert fresh != digest
    assert ha.decide(d.scope(), d.cp, d.approval.id, approved=True, expected_review=fresh, clock=d.clock)["ok"]


def test_a_contact_edit_after_approval_invalidates_the_authorization_durably(desk):
    d = desk
    _attest(d)
    digest = ha.review(d.scope(), d.approval.id)["review_revision"]
    ha.decide(d.scope(), d.cp, d.approval.id, approved=True, expected_review=digest, clock=d.clock)
    party = d.store.get_party(d.party.id)
    cm.replace(d.store, party.id, cm.revision(party), {"phone": "919812349999"})  # the 5.6 contact edit
    with pytest.raises(ha.HostedApprovalRefused) as e:
        ha.whatsapp_link(d.scope(), d.cp, d.approval.id, clock=d.clock)
    assert e.value.status == 409
    with d.store._read() as c:  # noqa: SLF001 - committed although the request was refused
        assert c.execute(select(hosted_approval_bindings.c.status)).scalar_one() == "invalidated"
    assert d.store.get_approval(d.approval.id).delivery_status == DeliveryStatus.refused
    _attest(d)  # re-attesting the new number never revives the old authorization
    with pytest.raises(ha.HostedApprovalRefused):
        ha.whatsapp_link(d.scope(), d.cp, d.approval.id, clock=d.clock)
    assert "authorization_invalidated" in _events(d, d.approval.id)


def test_withdrawing_permission_invalidates_every_awaiting_authorization(desk):
    d = desk
    _attest(d)
    ha.decide(d.scope(), d.cp, d.approval.id, approved=True,
              expected_review=ha.review(d.scope(), d.approval.id)["review_revision"], clock=d.clock)
    out = _attest(d, attest=False)
    assert out == {"party_id": d.party.id, "owner_attested": False, "generation": 2, "invalidated_authorizations": 1}
    with pytest.raises(ha.HostedApprovalRefused):
        ha.whatsapp_link(d.scope(), d.cp, d.approval.id, clock=d.clock)
    assert d.store.get_approval(d.approval.id).delivery_status == DeliveryStatus.refused
    assert _events(d, d.party.id) == ["permission_attested", "permission_withdrawn"]


def test_guardrails_still_decide_and_a_refusal_writes_nothing(desk):
    d = desk
    _attest(d)
    d.guard.verdict = "Not sent: G7 would leak a cost figure"
    review = ha.review(d.scope(), d.approval.id)
    assert not review["can_approve"] and "guardrail" in review["refusal"]
    with pytest.raises(ha.HostedApprovalRefused) as e:
        ha.decide(d.scope(), d.cp, d.approval.id, approved=True, expected_review="a" * 64, clock=d.clock)
    assert e.value.status == 409 and _count(d, hosted_approval_bindings) == 0
    assert d.store.get_approval(d.approval.id).status == ApprovalStatus.pending
    assert ha.decide(d.scope(), d.cp, d.approval.id, approved=False, note="no", clock=d.clock)["status"] == "rejected"
    assert d.store.get_approval(d.approval.id).status == ApprovalStatus.rejected


def _real_rate_request(d, approval_id: str, *, unit_name: str = "Alpha Fab") -> ApprovalRequest:
    """A request_rates approval exactly as the agent's tool drafts it (fixed template, confirmed rate in the book)."""
    from datetime import date, timedelta
    from decimal import Decimal
    from agent.templates import render
    from shared.models import Rate
    today = date.today()
    d.store.add_rate(Rate(party_id=d.party.id, material="MS angle", rate_per_kg_ex_gst=Decimal("84.00"),
                          gst_pct=Decimal("18"), basis="delivered", quoted_on=today,
                          valid_until=today + timedelta(days=30), is_firm=True, confirmed_by_owner=True))
    a = ApprovalRequest(id=approval_id, run_id="run_real", action="request_rates",
                        args={"material": "MS angle", "qty_hint": None},
                        preview_text=render("request_rates_no_qty", party_name=d.party.name, material="MS angle",
                                            unit_name=unit_name),
                        to_party_id=d.party.id, created_at=datetime.now(timezone.utc))
    d.store.add_approval(a)
    return a


def test_the_real_guardrails_pass_with_the_workspace_identity_and_refuse_anything_else(desk, monkeypatch):
    """No stub: api.approvals._refusal (G3/G7 template check with THIS workspace's business name, never the
    environment) decides. A preview rendered with another business name, or an expired quote, is refused."""
    d = desk
    monkeypatch.undo()  # the real guardrails
    monkeypatch.setenv("UNIT_NAME", "Some Other Business")  # the process environment is never consulted
    _attest(d)
    good = _real_rate_request(d, "appr_real")
    review = ha.review(d.scope(), good.id)
    assert review["can_approve"], review["refusal"]
    assert ha.decide(d.scope(), d.cp, good.id, approved=True, expected_review=review["review_revision"],
                     clock=d.clock)["status"] == "approved"
    forged = _real_rate_request(d, "appr_forged", unit_name="Some Other Business")
    assert ha.review(d.scope(), forged.id)["refusal"] == "approval business values changed or failed a guardrail"
    expired = ApprovalRequest(id="appr_quote", run_id="run_real", action="send_quote",
                              args={"enquiry_id": "enq_1", "valid_until": "2020-01-01"}, preview_text="Quote",
                              to_party_id=d.party.id, created_at=datetime.now(timezone.utc))
    d.store.add_approval(expired)
    with pytest.raises(ha.HostedApprovalRefused) as e:
        ha.decide(d.scope(), d.cp, expired.id, approved=True, expected_review="a" * 64, clock=d.clock)
    assert e.value.status == 409 and d.store.get_approval(expired.id).status == ApprovalStatus.pending


# ================================================================ trial workspaces
def test_a_trial_owner_can_approve_fictional_work_without_outbound_authorization(tmp_path, monkeypatch):
    d = Desk(tmp_path, kind="trial", unit_name=None)
    try:
        party = d.add_party()
        d.store.add_approval(ApprovalRequest(id="appr_t", run_id="run_t", action="request_rates", args={},
                                             preview_text="hi", to_party_id=party.id,
                                             created_at=datetime.now(timezone.utc)))
        monkeypatch.setattr(approvals, "_refusal", lambda *_: None)
        for call in (lambda: ha.set_permission(d.scope(), d.cp, party.id, attest=True,
                                               expected_revision=cm.revision(party), clock=d.clock),
                     lambda: ha.whatsapp_link(d.scope(), d.cp, "appr_t", clock=d.clock)):
            with pytest.raises(ha.HostedApprovalRefused) as e:
                call()
            assert e.value.status == 403
        review = ha.review(d.scope(), "appr_t")
        assert review["can_approve"] and review["review_revision"] and review["recipient_permission"] is False
        decided = ha.decide(d.scope(), d.cp, "appr_t", approved=True,
                            expected_review=review["review_revision"], clock=d.clock)
        assert decided == {"ok": True, "status": "approved", "delivery_status": None, "sent_verified": False}
        with pytest.raises(ha.HostedApprovalRefused) as e:
            ha.whatsapp_link(d.scope(), d.cp, "appr_t", clock=d.clock)
        assert e.value.status == 403
        assert _count(d, hosted_approval_bindings) == 0 and _count(d, hosted_contact_permissions) == 0
    finally:
        d.close()


def test_trial_rate_request_uses_real_guardrails_and_still_cannot_send(tmp_path):
    d = Desk(tmp_path, kind="trial")
    try:
        d.party = d.add_party(phone="000000000101")
        approval = _real_rate_request(d, "appr_trial_real")
        review = ha.review(d.scope(), approval.id)
        assert review["can_approve"], review["refusal"]
        assert review["recipient"]["phone"] == "" and not review["recipient_permission"]
        assert ha.decide(d.scope(), d.cp, approval.id, approved=True,
                         expected_review=review["review_revision"], clock=d.clock)["status"] == "approved"
        assert _count(d, hosted_approval_bindings) == 0
        with pytest.raises(ha.HostedApprovalRefused) as blocked:
            ha.whatsapp_link(d.scope(), d.cp, approval.id, clock=d.clock)
        assert blocked.value.status == 403
    finally:
        d.close()


# ================================================================ transactional authority (the fence)
@pytest.mark.parametrize("revoke", ["suspend_workspace", "remove_membership", "disable_account", "logout",
                                    "session_expired", "member_not_owner"])
def test_withdrawn_authority_refuses_the_write_and_nothing_is_committed(desk, revoke):
    d = desk
    _attest(d)
    digest = ha.review(d.scope(), d.approval.id)["review_revision"]
    scope = d.scope()
    if revoke == "suspend_workspace":
        d.adm.suspend_workspace("wsA")
    elif revoke == "remove_membership":
        d.adm.remove_membership("asha", "wsA")
    elif revoke == "disable_account":
        d.adm.set_status("asha", "disabled")
    elif revoke == "logout":
        d.cp.revoke_session(scope.principal.session_key, d.clock, "logout")
    elif revoke == "session_expired":
        d.clock.advance(days=8)
    else:
        d.add_member()
        scope = d.scope(member=True)
    with pytest.raises((ConsequentialRefused, ha.HostedApprovalRefused)):
        ha.decide(scope, d.cp, d.approval.id, approved=True, expected_review=digest, clock=d.clock)
    assert d.store.get_approval(d.approval.id).status == ApprovalStatus.pending
    assert _count(d, hosted_approval_bindings) == 0 and _count(d, approval_deliveries) == 0


def test_a_closed_request_scope_grants_nothing(desk):
    d = desk
    scope = d.scope()
    scope.close()
    with pytest.raises(ha.HostedApprovalRefused) as e:  # refused before any transaction opens
        _attest(d, scope=scope)
    assert e.value.status == 403 and _count(d, hosted_contact_permissions) == 0
    from api.consequential import owner_fence
    with pytest.raises(ConsequentialRefused):  # and the fence itself refuses a closed scope
        with owner_fence(d.cp, scope, clock=d.clock):
            pass


def test_concurrent_decisions_have_exactly_one_winner(desk):
    d = desk
    _attest(d)
    digest = ha.review(d.scope(), d.approval.id)["review_revision"]

    def attempt(_):
        try:
            return ha.decide(d.scope(), d.cp, d.approval.id, approved=True, expected_review=digest,
                             clock=d.clock)["status"]
        except ha.HostedApprovalRefused as exc:
            return exc.status

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(attempt, range(4)))
    assert sorted(outcomes, key=str) == [409, 409, 409, "approved"]
    assert _count(d, hosted_approval_bindings) == 1 and _count(d, approval_deliveries) == 1


# ================================================================ boundaries kept
def test_the_legacy_hosted_decision_path_refuses_in_hosted_mode(monkeypatch):
    monkeypatch.setattr(wc, "is_hosted", lambda: True)
    with pytest.raises(HTTPException) as e:
        approvals.decide("appr_1", True, "owner")
    assert e.value.status_code == 403


def test_legacy_local_databases_never_get_the_hosted_tables(tmp_path):
    from sqlalchemy import inspect
    from api.store_sql import HOSTED_TABLES, hosted_metadata
    assert not set(HOSTED_TABLES) & set(metadata.tables)  # separate MetaData: legacy create_all cannot see them
    assert not set(hosted_metadata.tables) & set(metadata.tables)
    s = SqlStore(f"sqlite:///{(tmp_path / 'local.db').as_posix()}")
    try:
        assert set(inspect(s.engine).get_table_names()) == set(metadata.tables) | {"id_counter"} \
            or set(inspect(s.engine).get_table_names()) == set(metadata.tables)
        assert not set(HOSTED_TABLES) & set(inspect(s.engine).get_table_names())
    finally:
        s.close()


def test_hosted_approval_routes_are_404_locally():
    from fastapi.testclient import TestClient
    from api.main import app
    c = TestClient(app)
    for method, path in (("GET", "/hosted/approvals/appr_1/review"), ("POST", "/hosted/approvals/appr_1/decide"),
                         ("POST", "/hosted/approvals/appr_1/whatsapp-link"), ("GET", "/hosted/approvals/a/audit"),
                         ("POST", "/hosted/approvals/appr_1/manual-sent"), ("PUT", "/contacts/s_1/permission"),
                         ("POST", "/hosted/agent/jobs"), ("GET", "/hosted/agent/jobs/job_x"),
                         ("POST", "/hosted/agent/jobs/job_x/cancel")):
        assert c.request(method, path, json={}).status_code == 404, (method, path)


def test_the_activation_requirements_record_the_5_7_5_8_limits_and_prerequisites():
    from api import workspace_context as wc
    reqs = " ".join(wc.HOSTED_ACTIVATION_REQUIREMENTS)
    for needle in ("not proof of sending", "not provider-verified", "no automatic outbound", "--runtime-role",
                   "append-only BY DATABASE PRIVILEGE", "TWO transactions", "AuthorizationUnconfirmed", "cannot be retracted",
                   "one-hour cache and daily refresh", "ONE transaction", "udyog_authz", "NON-superuser control-schema owner",
                   "install-authorization", "UNAVAILABLE in hosted execution", "REPEATABLE READ", "reviewed tools",
                   "requires review before a durable agent job", "NOT full serializability", "FINAL deployment", "runtime credentials",
                   "NTP-synchronised UTC", "AGENT_EXECUTION_ENABLED=1",
                   "control schema version 3", "never replayed", "trial workspaces never send outbound"):
        assert needle in reqs, needle
    assert wc.HOSTED_ACTIVATION_ENABLED is False
