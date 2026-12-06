"""Costing text shows party names, not ids (Priyanshu's request, 2026-12-06). Numbers and id fields unchanged."""
from decimal import Decimal as D

from agent.store import InMemoryStore
from agent.tools.math_tools import with_party_names
from shared.models import CostLine, EnquiryResult, Party, PricePoint, Light


def _result():
    return EnquiryResult(
        enquiry_id="e1", expected_cost=D("99.36"), worst_cost=D("101.38"),
        breakdown=[CostLine(label="steel (s_sharma, Rs 84.20/kg delivered)", per_piece=D("67.36"))],
        best_supplier_id="s_sharma", price_points=[PricePoint(name="floor", price=D("119.27"),
        profit_per_piece=D("17.89"), margin_pct=D("0.15"), light=Light.amber)], walk_away=D("119.27"),
        reasons=["steel from s_sharma is the biggest cost"], options=["ask s_sharma for a firm written rate",
        "switch to t_unknown"], warnings=["stale: s_gupta"])


def test_ids_become_names_in_text_only():
    s = InMemoryStore(parties=[Party(id="s_sharma", name="Sharma Steel", type="supplier", phone="1"),
                               Party(id="s_gupta", name="Gupta Metals", type="supplier", phone="2")])
    r = with_party_names(_result(), s)
    assert r.breakdown[0].label == "steel (Sharma Steel, Rs 84.20/kg delivered)"
    assert r.options == ["ask Sharma Steel for a firm written rate", "switch to t_unknown"]  # unknown id left as is
    assert r.reasons == ["steel from Sharma Steel is the biggest cost"] and r.warnings == ["stale: Gupta Metals"]
    assert r.best_supplier_id == "s_sharma" and r.breakdown[0].per_piece == D("67.36")
