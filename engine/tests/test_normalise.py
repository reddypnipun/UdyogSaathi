"""N1.4 normaliser tests. OWNER: Nipun. Run: pytest -q engine/tests/test_normalise.py"""
from datetime import date
from decimal import Decimal as D

from engine.money import r2
from engine.normalise import normalise
from shared.models import Basis, FreightRate, Missing, Party, PartyType, QuoteDraft, Rate

TODAY = date(2026, 12, 4)
SUP = Party(id="s1", name="Sharma Steel", type=PartyType.supplier, phone="910000000001")
TRN = Party(id="t1", name="Transporter A", type=PartyType.transporter, phone="910000000011")


def q(**kw):
    base = dict(party_kind="supplier", material="MS angle", rate=D("84"), unit="kg", gst_mode="excluded",
                basis="delivered")
    base.update(kw)
    return QuoteDraft(**base)


def test_per_kg_excluded_delivered():
    r = normalise(q(), TODAY, SUP)
    assert isinstance(r, Rate)
    assert r.rate_per_kg_ex_gst == D("84") and r.basis == Basis.delivered and r.party_id == "s1"


def test_grade_and_size_remain_in_comparable_material_key():
    specified = normalise(q(grade="IS 2062", size="40x40x5"), TODAY, SUP)
    assert specified.material == "MS angle IS 2062 40x40x5"
    already_named = normalise(q(material="MS angle 40x40x5", size="40x40x5"), TODAY, SUP)
    assert already_named.material == "MS angle 40x40x5"


def test_per_tonne():
    r = normalise(q(rate=D("78500"), unit="tonne"), TODAY, SUP)
    assert r.rate_per_kg_ex_gst == D("78.5")


def test_per_quintal():
    r = normalise(q(rate=D("8450"), unit="quintal"), TODAY, SUP)
    assert r.rate_per_kg_ex_gst == D("84.5")


def test_per_piece_needs_weight():
    assert normalise(q(rate=D("70"), unit="piece"), TODAY, SUP).missing == ["kg_per_piece"]
    r = normalise(q(rate=D("70"), unit="piece"), TODAY, SUP, kg_per_piece=D("0.8"))
    assert r.rate_per_kg_ex_gst == D("87.5")


def test_gst_included_is_removed():
    r = normalise(q(rate=D("8260"), unit="quintal", gst_mode="included", gst_pct=D("18")), TODAY, SUP)
    assert r2(r.rate_per_kg_ex_gst) == D("70.00")
    assert r.gst_pct == D("18")


def test_gst_included_without_pct_is_missing_not_assumed():
    out = normalise(q(gst_mode="included"), TODAY, SUP)
    assert isinstance(out, Missing) and out.missing == ["gst_pct"]


def test_gst_unknown_is_missing():
    assert normalise(q(gst_mode="unknown"), TODAY, SUP).missing == ["gst_mode"]


def test_ex_works_kept_and_no_freight_added_here():
    r = normalise(q(rate=D("80"), basis="ex_works"), TODAY, SUP)
    assert r.basis == Basis.ex_works and r.freight_per_kg is None and r.rate_per_kg_ex_gst == D("80")


def test_missing_basis_unit_rate_material_listed_together():
    out = normalise(QuoteDraft(party_kind="supplier", rate=D("82")), TODAY, SUP)
    assert set(out.missing) == {"material", "unit", "gst_mode", "basis"}


def test_missing_rate():
    assert "rate" in normalise(q(rate=None), TODAY, SUP).missing


def test_zero_or_negative_rate_rejected():
    assert normalise(q(rate=D("0")), TODAY, SUP).missing == ["rate"]


def test_validity_assumed_when_not_said():
    r = normalise(q(), TODAY, SUP)
    assert r.valid_until == date(2026, 12, 11) and r.validity_assumed is True and r.is_firm is False


def test_written_with_validity_is_firm():
    r = normalise(q(valid_until=date(2026, 12, 6), is_written=True), TODAY, SUP)
    assert r.valid_until == date(2026, 12, 6) and r.validity_assumed is False and r.is_firm is True


def test_voice_note_with_validity_is_not_firm():
    assert normalise(q(valid_until=date(2026, 12, 6), is_written=False), TODAY, SUP).is_firm is False


def test_never_confirmed_by_normaliser():
    assert normalise(q(), TODAY, SUP).confirmed_by_owner is False


def test_trip_unit_for_supplier_is_missing_unit():
    assert normalise(q(unit="trip"), TODAY, SUP).missing == ["unit"]


def test_transporter_to_freight_rate():
    d = QuoteDraft(party_kind="transporter", rate=D("1800"), unit="trip", route_from="Mandi Gobindgarh",
                   route_to="Ludhiana unit", truck_capacity_kg=D("1000"), loading_charge=D("100"),
                   unloading_charge=D("100"))
    f = normalise(d, TODAY, TRN)
    assert isinstance(f, FreightRate)
    assert f.trip_rate + f.loading + f.unloading + f.waiting == D("2000")
    assert f.is_verbal is True and f.confirmed_by_owner is False and f.valid_until == date(2027, 1, 3)


def test_transporter_missing_capacity_and_route_asks():
    d = QuoteDraft(party_kind="transporter", rate=D("1500"), unit="trip")
    out = normalise(d, TODAY, TRN)
    assert set(out.missing) == {"route_from", "route_to", "truck_capacity_kg"}
