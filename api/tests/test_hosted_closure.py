"""Batch 5.7/5.8 final closure: OFFLINE regressions for the defects and guarantees found in the closure review.
OWNER: Tarang. PostgreSQL-only behaviour (lost control connections, row locks, privileges, claim order with ties) is in
api/tests/test_hosted_pg.py.

  C1  a contact edit invalidates the recipient permission and every awaiting authorization EAGERLY, so restoring the
      previous value (A -> B -> A) never revives them (the revision is a content hash)
  C2  the REAL G5 / G8 / tampered-preview guardrails refuse through the hosted decision path (a costed quote drafted
      by the real agent tools; nothing controlled)
  C3  an owner's confirmation after the link was issued is recorded truthfully even if the authorization was
      invalidated afterwards (the link cannot be retracted); never without an issued link
  C4  a write whose authorization cannot be confirmed AFTER the workspace commit is reported as such and compensated
      in the restrictive direction (binding invalidated / permission withdrawn / link withheld)
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal as D

import pytest
from sqlalchemy import select, update

import api.deps
import api.main
from api import approvals, consequential, contact_management as cm, hosted_approvals as ha
from api import workspace_context as wc
from api.store_sql import approvals as approval_rows, hosted_approval_bindings, hosted_contact_permissions, parties
from api.tests.hosted_fixtures import OWNER_ID, OWNER_KEY, OWNER_PHONE, WS_A, Desk
from shared.models import ApprovalRequest, ApprovalStatus, Basis, DeliveryStatus, Rate

BUYER_PHONE = "919822200021"  # a real-format number (the seed's demo buyer number is fictional)


# ---------------------------------------------------------------- C1, C3, C4: request_rates on a fixed template
@pytest.fixture
def desk(tmp_path):
    d = Desk(tmp_path)
    d.party = d.add_party()
    d.approval = ApprovalRequest(id="appr_1", run_id="run_1", action="request_rates",
                                 args={"material": "MS angle", "qty_hint": None},
                                 preview_text="Please send your rate for MS angle", to_party_id=d.party.id,
                                 created_at=datetime.now(timezone.utc))
    d.store.add_approval(d.approval)
    yield d
    d.close()


@pytest.fixture
def pass_guardrails(monkeypatch):
    monkeypatch.setattr(approvals, "_refusal", lambda store, pending: None)


def _attest(d, attest=True):
    party = d.store.get_party(d.party.id)
    return ha.set_permission(d.scope(), d.cp, party.id, attest=attest, expected_revision=cm.revision(party),
                             clock=d.clock)


def _approve(d):
    ha.decide(d.scope(), d.cp, d.approval.id, approved=True,
              expected_review=ha.review(d.scope(), d.approval.id)["review_revision"], clock=d.clock)


def _binding(d):
    with d.store._read() as c:  # noqa: SLF001
        return c.execute(select(hosted_approval_bindings)).first()


def _permission(d):
    with d.store._read() as c:  # noqa: SLF001
        return c.execute(select(hosted_contact_permissions)).first()


def test_c1_a_contact_changed_and_restored_never_revives_permission_or_authorization(desk, pass_guardrails):
    d = desk
    _attest(d)
    _approve(d)
    original = d.store.get_party(d.party.id)
    changed = cm.replace(d.store, original.id, cm.revision(original), {"phone": "919812349999"})
    cm.replace(d.store, original.id, cm.revision(changed), {"phone": original.phone})  # A -> B -> A
    assert cm.revision(d.store.get_party(d.party.id)) == cm.revision(original)  # the content hash is identical again
    assert _binding(d).status == "invalidated" and not _permission(d).active
    with pytest.raises(ha.HostedApprovalRefused) as e:
        ha.whatsapp_link(d.scope(), d.cp, d.approval.id, clock=d.clock)
    assert e.value.status == 409
    assert ha.review(d.scope(), d.approval.id)["status"] == "approved"
    assert d.store.get_approval(d.approval.id).delivery_status == DeliveryStatus.refused
    events = [x["event"] for x in ha.audit_trail(d.scope(), d.party.id)]
    assert events.count("permission_invalidated") == 1  # the second edit found nothing left to invalidate


def test_c1_an_unrelated_contact_field_edit_also_requires_a_fresh_attestation(desk, pass_guardrails):
    d = desk
    _attest(d)
    party = d.store.get_party(d.party.id)
    cm.replace(d.store, party.id, cm.revision(party), {"name": "Supplier One Pvt Ltd"})
    assert not _permission(d).active
    assert ha.review(d.scope(), d.approval.id)["refusal"] == "recipient permission required"
    _attest(d)  # an explicit new attestation at the new revision works
    assert ha.review(d.scope(), d.approval.id)["can_approve"]


def test_c3_confirmation_after_a_later_invalidation_is_recorded_truthfully(desk, pass_guardrails):
    d = desk
    _attest(d)
    _approve(d)
    ha.whatsapp_link(d.scope(), d.cp, d.approval.id, clock=d.clock)  # disclosed: cannot be retracted
    _attest(d, attest=False)  # withdrawn after the link was issued
    assert _binding(d).status == "invalidated"
    with pytest.raises(ha.HostedApprovalRefused):
        ha.whatsapp_link(d.scope(), d.cp, d.approval.id, clock=d.clock)  # no new link
    out = ha.owner_confirmed_sent(d.scope(), d.cp, d.approval.id, clock=d.clock)
    assert out["delivery_status"] == "owner_confirmed_sent" and out["sent_verified"] is False
    assert out["after_invalidation"] is True
    assert _binding(d).status == "owner_confirmed_sent"
    detail = [x for x in ha.audit_trail(d.scope(), d.approval.id) if x["event"] == "owner_confirmed_sent"][0]["detail"]
    assert detail == {"after_invalidation": True}


def test_c3_no_confirmation_without_an_issued_link_even_when_invalidated(desk, pass_guardrails):
    d = desk
    _attest(d)
    _approve(d)
    _attest(d, attest=False)
    with pytest.raises(ha.HostedApprovalRefused) as e:
        ha.owner_confirmed_sent(d.scope(), d.cp, d.approval.id, clock=d.clock)
    assert e.value.status == 409 and _binding(d).status == "invalidated"


class _LoseControlAfterCommit:
    """The control transaction's liveness check fails only AFTER the workspace commit (the connection was lost in
    between): exactly the case a pre-commit check cannot see."""

    def __init__(self, monkeypatch):
        self.armed = False
        real = consequential.Fence.held

        def held(fence):
            if self.armed and fence.workspace_committed:
                raise consequential.ConsequentialRefused("authorization unavailable")
            return real(fence)
        monkeypatch.setattr(consequential.Fence, "held", held)


def test_c4_an_unconfirmed_decision_is_reported_and_its_authorization_invalidated(desk, pass_guardrails, monkeypatch):
    d = desk
    _attest(d)
    lose = _LoseControlAfterCommit(monkeypatch)
    digest = ha.review(d.scope(), d.approval.id)["review_revision"]
    lose.armed = True
    with pytest.raises(consequential.AuthorizationUnconfirmed):
        ha.decide(d.scope(), d.cp, d.approval.id, approved=True, expected_review=digest, clock=d.clock)
    lose.armed = False
    assert d.store.get_approval(d.approval.id).status == ApprovalStatus.approved  # it DID commit (reported, not hidden)
    assert _binding(d).status == "invalidated"  # compensated: never usable for a link
    with pytest.raises(ha.HostedApprovalRefused):
        ha.whatsapp_link(d.scope(), d.cp, d.approval.id, clock=d.clock)


def test_c4_an_unconfirmed_attestation_is_withdrawn_and_an_unconfirmed_link_is_withheld(desk, pass_guardrails,
                                                                                         monkeypatch):
    d = desk
    lose = _LoseControlAfterCommit(monkeypatch)
    lose.armed = True
    with pytest.raises(consequential.AuthorizationUnconfirmed):
        _attest(d)
    lose.armed = False
    assert not _permission(d).active  # compensated
    _attest(d)
    _approve(d)
    lose.armed = True
    with pytest.raises(consequential.AuthorizationUnconfirmed):  # the URL is never returned
        ha.whatsapp_link(d.scope(), d.cp, d.approval.id, clock=d.clock)
    lose.armed = False
    assert _binding(d).status == "invalidated"


def test_c4_a_pre_commit_loss_rolls_the_workspace_write_back(desk, pass_guardrails, monkeypatch):
    d = desk
    _attest(d)
    digest = ha.review(d.scope(), d.approval.id)["review_revision"]
    monkeypatch.setattr(consequential.Fence, "held",
                        lambda fence: (_ for _ in ()).throw(consequential.ConsequentialRefused("gone")))
    with pytest.raises(consequential.ConsequentialRefused) as e:
        ha.decide(d.scope(), d.cp, d.approval.id, approved=True, expected_review=digest, clock=d.clock)
    assert not isinstance(e.value, consequential.AuthorizationUnconfirmed)
    assert d.store.get_approval(d.approval.id).status == ApprovalStatus.pending and _binding(d) is None


# ---------------------------------------------------------------- C2: the real guardrails on a real costed quote
from api.tests.test_approval_lifecycle import DECIDE_DAY, ENQ_DAY, UNIT, quote_run  # noqa: E402


@pytest.fixture
def quote_desk(tmp_path, monkeypatch):
    for k, v in {"WHATSAPP_DRY_RUN": "1", "USE_FAKE_LLM": "1", "UNIT_NAME": UNIT, "OWNER_PHONE": OWNER_PHONE}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(approvals, "_today", lambda: DECIDE_DAY)
    monkeypatch.setattr(api.main, "_today", lambda: DECIDE_DAY)
    # quote_run assigns api.deps.get_llm directly: register the original so teardown restores it (no leak)
    monkeypatch.setattr(api.deps, "get_llm", api.deps.get_llm)
    d = Desk(tmp_path, unit_name=UNIT)
    d.store.seed()
    with d.store._write() as c:  # noqa: SLF001 - the demo buyer gets a real-format number (fictional ones refuse)
        c.execute(update(parties).where(parties.c.id == "b_auto").values(phone=BUYER_PHONE))
    monkeypatch.setattr(api.deps, "get_store", lambda: d.store)
    monkeypatch.setattr(api.main, "get_store", lambda: d.store)
    d.verdicts = []
    real = approvals._refusal  # noqa: SLF001

    def spy(store, pending):  # records the REAL verdict; never changes it
        out = real(store, pending)
        d.verdicts.append(out)
        return out
    monkeypatch.setattr(approvals, "_refusal", spy)
    yield d
    d.close()


def _quote(d, **kw):
    """The real agent drafts the quote under this workspace's trusted business identity (as a hosted run does)."""
    from agent.business_identity import BusinessIdentity, bind_business_identity
    with bind_business_identity(BusinessIdentity(WS_A.name, UNIT)):
        return quote_run(d.store, **kw)


def _quote_scope(d):
    p = wc.Principal(OWNER_ID, "asha", "wsA", wc.OWNER, session_key=OWNER_KEY)
    return wc.WorkspaceScope("wsA", WS_A, d.store, wc.WorkspaceConfig(OWNER_PHONE, UNIT), p, "business")


def _attest_buyer(d, scope):
    party = d.store.get_party("b_auto")
    ha.set_permission(scope, d.cp, party.id, attest=True, expected_revision=cm.revision(party), clock=d.clock)


def test_c2_a_valid_quote_passes_the_real_guardrails_on_the_hosted_path(quote_desk):
    d, scope = quote_desk, _quote_scope(quote_desk)
    _run, a = _quote(d)
    _attest_buyer(d, scope)
    review = ha.review(scope, a.id)
    assert review["can_approve"], (review["refusal"], d.verdicts)
    out = ha.decide(scope, d.cp, a.id, approved=True, expected_review=review["review_revision"], clock=d.clock)
    assert out["status"] == "approved" and d.verdicts[-1] is None


def test_c2_g5_a_raised_floor_refuses_a_walk_away_quote_on_the_hosted_path(quote_desk):
    d, scope = quote_desk, _quote_scope(quote_desk)
    _run, a = _quote(d, price="walk_away")
    _attest_buyer(d, scope)
    d.store.save_settings(d.store.settings().model_copy(update={"floor_pct": D("0.18"), "target_pct": D("0.21")}))
    assert ha.review(scope, a.id)["refusal"] == "approval business values changed or failed a guardrail"
    assert "G5" in d.verdicts[-1]
    with pytest.raises(ha.HostedApprovalRefused):
        ha.decide(scope, d.cp, a.id, approved=True, expected_review="a" * 64, clock=d.clock)
    assert "G5" in d.verdicts[-1] and d.store.get_approval(a.id).status == ApprovalStatus.pending


def test_c2_g8_a_best_rate_gone_stale_refuses_on_the_hosted_path(quote_desk):
    d, scope = quote_desk, _quote_scope(quote_desk)
    d.store.add_rate(Rate(party_id="s_new", material="MS angle", rate_per_kg_ex_gst=D("70"), gst_pct=D("18"),
                          basis=Basis.delivered, quoted_on=ENQ_DAY, valid_until=ENQ_DAY, confirmed_by_owner=True))
    _run, a = _quote(d)  # fresh and best on the drafting day; stale on the decision day
    _attest_buyer(d, scope)
    assert ha.review(scope, a.id)["can_approve"] is False and "G8" in d.verdicts[-1]


def test_c2_a_tampered_preview_is_refused_by_the_real_checks_on_the_hosted_path(quote_desk):
    d, scope = quote_desk, _quote_scope(quote_desk)
    _run, a = _quote(d)
    _attest_buyer(d, scope)
    walk_away = d.store.get_result(a.args["enquiry_id"]).walk_away
    with d.store._write() as c:  # noqa: SLF001 - an internal cost figure smuggled into the outbound text
        c.execute(update(approval_rows).where(approval_rows.c.id == a.id)
                  .values(preview_text=a.preview_text + f" (our floor is {walk_away})"))
    assert ha.review(scope, a.id)["can_approve"] is False and d.verdicts[-1]
