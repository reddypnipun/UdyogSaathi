"""Hosted rate decisions reuse the original guarded store rule with owner authorization."""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from api.consequential import ConsequentialRefused
from api.hosted_rate_routes import decide_rate, _queue_rejection_followup
from api.hosted_execution import ExecutionPolicy, JobRepository
from api.tests.hosted_fixtures import Desk
from shared.models import Basis, Rate


def test_owner_can_confirm_once_and_member_cannot_decide(tmp_path):
    desk = Desk(tmp_path)
    try:
        party = desk.add_party()
        rate = Rate(party_id=party.id, material="MS angle", rate_per_kg_ex_gst=Decimal("90"),
                    basis=Basis.delivered, quoted_on=date(2026, 12, 15), valid_until=date(2026, 12, 25))
        rate_id = desk.store.add_rate(rate)
        desk.add_member()
        with pytest.raises(ConsequentialRefused):
            decide_rate(desk.scope(member=True), desk.cp, rate_id, True, clock=desk.clock)
        assert not desk.store.get_rate(rate_id).confirmed_by_owner
        assert decide_rate(desk.scope(), desk.cp, rate_id, True, clock=desk.clock)["status"] == "confirmed"
        assert decide_rate(desk.scope(), desk.cp, rate_id, True, clock=desk.clock)["status"] == "already_confirmed"
        with pytest.raises(HTTPException) as conflict:
            decide_rate(desk.scope(), desk.cp, rate_id, False, clock=desk.clock)
        assert conflict.value.status_code == 409
        assert desk.store.get_rate(rate_id).confirmed_by_owner
    finally:
        desk.close()


def test_owner_rejection_stays_out_of_costing(tmp_path):
    desk = Desk(tmp_path)
    try:
        party = desk.add_party()
        rate = Rate(party_id=party.id, material="MS angle", rate_per_kg_ex_gst=Decimal("95"),
                    basis=Basis.delivered, quoted_on=date(2026, 12, 15), valid_until=date(2026, 12, 25))
        rate_id = desk.store.add_rate(rate)
        assert decide_rate(desk.scope(), desk.cp, rate_id, False, clock=desk.clock)["status"] == "rejected"
        assert desk.store.get_rate(rate_id).rejected_by_owner
        assert desk.store.rates_for("MS angle", include_unconfirmed=True) == []
        policy = ExecutionPolicy(provider_budget_units=20, workspace_budget_units=10, trial_budget_units=2,
                                 units_per_job=2, max_concurrent=1, max_concurrent_per_workspace=1,
                                 max_queued_per_workspace=3)
        repo = JobRepository(desk.control, policy, clock=desk.clock)
        runtime = SimpleNamespace(authenticator=SimpleNamespace(control=desk.cp, _clock=desk.clock),
                                  execution=SimpleNamespace(repo=repo))
        _queue_rejection_followup(desk.scope(), runtime, rate_id)
        _queue_rejection_followup(desk.scope(), runtime, rate_id)
        claim = repo.claim("test-worker")
        assert claim.kind == "owner_message" and "Ask the owner what was wrong" in claim.text
        assert repo.claim("test-worker") is None  # repeated rejection never creates a second follow-up
    finally:
        desk.close()
