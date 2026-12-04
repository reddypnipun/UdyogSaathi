"""Landed cost per kg and supplier ranking (N2.3)."""
from datetime import date
from decimal import Decimal as D

from engine.landed import landed_per_kg, rank_suppliers
from shared.models import Basis, Missing, Rate


def rate(pid, r, basis=Basis.ex_works, **kw):
    return Rate(party_id=pid, material="MS", rate_per_kg_ex_gst=D(r), basis=basis,
                quoted_on=date(2026, 12, 1), valid_until=date(2026, 12, 31), **kw)


def lines(breakdown):
    return {c.label: c.per_piece for c in breakdown}


def test_ex_works_adds_passed_freight():
    total, bd = landed_per_kg(rate("far", "80"), D("5"))
    assert total == D("85")
    assert lines(bd)["freight"] == D("5")


def test_ex_works_prefers_its_own_freight_per_kg():
    total, _ = landed_per_kg(rate("far", "80", freight_per_kg=D("3")), D("5"))
    assert total == D("83")


def test_delivered_ignores_freight():
    total, bd = landed_per_kg(rate("near", "84.20", basis=Basis.delivered), D("5"))
    assert total == D("84.20")
    assert lines(bd)["freight"] == D("0")


def test_loading_per_kg_is_added():
    total, _ = landed_per_kg(rate("s", "80", loading_per_kg=D("0.50")), D("5"))
    assert total == D("85.50")


def test_terms_line_is_zero_and_says_not_included():
    _, bd = landed_per_kg(rate("s", "80"), D("5"))
    assert lines(bd)["terms not included"] == D("0")


def test_gst_added_only_when_not_claimable():
    claimable, _ = landed_per_kg(rate("s", "100", gst_pct=D("18")), D("0"))
    assert claimable == D("100")
    not_claimable, bd = landed_per_kg(rate("s", "100", gst_pct=D("18"), gst_claimable=False), D("0"))
    assert not_claimable == D("118")
    assert lines(bd)["GST (not claimable)"] == D("18")


def test_gst_not_claimable_without_a_pct_is_missing_never_18():
    assert landed_per_kg(rate("s", "100", gst_claimable=False), D("0")) == Missing(missing=["gst_pct"])


def test_ex_works_with_no_freight_anywhere_is_missing():
    assert landed_per_kg(rate("s", "80"), None) == Missing(missing=["freight_per_kg"])


def test_delivered_needs_no_freight():
    total, _ = landed_per_kg(rate("s", "84.20", basis=Basis.delivered), None)
    assert total == D("84.20")


def test_rank_delivered_beats_cheaper_ex_works():
    ranked = rank_suppliers([rate("far", "80"), rate("near", "84.20", basis=Basis.delivered)], D("5"))
    assert [r.party_id for r, _ in ranked] == ["near", "far"]
    assert dict((r.party_id, v) for r, v in ranked) == {"near": D("84.20"), "far": D("85.00")}


def test_rank_leaves_out_rates_that_cannot_be_costed():
    bad = rate("bad", "50", gst_claimable=False)  # no gst_pct -> Missing, so it cannot win on a guess
    ranked = rank_suppliers([bad, rate("ok", "80")], D("5"))
    assert [r.party_id for r, _ in ranked] == ["ok"]
