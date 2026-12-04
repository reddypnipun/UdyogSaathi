"""N2.1 normaliser edge cases and the slot for Pallavi's real QuoteDrafts. OWNER: Nipun."""
import json
from datetime import date
from decimal import Decimal as D
from pathlib import Path

from engine.money import r2
from engine.normalise import normalise
from shared.models import Missing, Party, PartyType, QuoteDraft, Rate

TODAY = date(2026, 12, 4)
SUP = Party(id="s1", name="Sharma Steel", type=PartyType.supplier, phone="910000000001")


def q(**kw):
    base = dict(party_kind="supplier", material="MS angle", rate=D("84"), unit="kg", gst_mode="excluded",
                basis="delivered")
    base.update(kw)
    return QuoteDraft(**base)


def test_per_tonne_with_gst_included():
    # Rs 99,356 per tonne including 18% GST = Rs 84.20/kg ex GST
    r = normalise(q(rate=D("99356"), unit="tonne", gst_mode="included", gst_pct=D("18")), TODAY, SUP)
    assert r.rate_per_kg_ex_gst == D("84.2") and r.gst_pct == D("18")


def test_per_quintal_with_gst_included_rounds_only_at_the_end():
    r = normalise(q(rate=D("9900"), unit="quintal", gst_mode="included", gst_pct=D("18")), TODAY, SUP)
    assert r2(r.rate_per_kg_ex_gst) == D("83.90")  # 99 / 1.18 = 83.898...
    assert r.rate_per_kg_ex_gst != r2(r.rate_per_kg_ex_gst)  # not rounded inside the engine


def test_spoken_rupees_and_paise_is_the_same_number():
    # "84 rupaye 20 paise" reaches the engine as 84.20 from the extractor
    assert normalise(q(rate=D("84.20")), TODAY, SUP).rate_per_kg_ex_gst == D("84.20")


def test_validity_in_the_past_is_still_returned():
    r = normalise(q(valid_until=date(2026, 11, 30)), TODAY, SUP)
    assert isinstance(r, Rate) and r.valid_until == date(2026, 11, 30)  # the stale check in cost_enquiry handles it


def test_material_name_is_trimmed():
    assert normalise(q(material="  MS angle "), TODAY, SUP).material == "MS angle"


def test_gst_excluded_keeps_any_pct_said():
    r = normalise(q(gst_pct=D("18")), TODAY, SUP)
    assert r.rate_per_kg_ex_gst == D("84") and r.gst_pct == D("18")


def test_piece_rate_with_weight():
    r = normalise(q(rate=D("67.36"), unit="piece"), TODAY, SUP, kg_per_piece=D("0.8"))
    assert r.rate_per_kg_ex_gst == D("84.2")


def test_payment_terms_are_kept():
    assert normalise(q(payment_terms_days=30), TODAY, SUP).terms_days == 30


CASES = json.loads((Path(__file__).parent / "real_quote_drafts.json").read_text(encoding="utf-8"))["cases"]


def test_real_quote_drafts():
    """Each case: {"name", "quoted_on", "draft": {...QuoteDraft}, "expect": {"rate_per_kg_ex_gst": "84.20", ...}
    or "expect_missing": ["gst_pct"]}. Passes while the list is empty; every real case added must pass."""
    for c in CASES:
        out = normalise(QuoteDraft(**c["draft"]), date.fromisoformat(c["quoted_on"]), SUP)
        if "expect_missing" in c:
            assert isinstance(out, Missing) and sorted(out.missing) == sorted(c["expect_missing"]), c["name"]
            continue
        assert not isinstance(out, Missing), (c["name"], out)
        for field, want in c["expect"].items():
            got = getattr(out, field)
            got = getattr(got, "value", got)  # enums compare by value ("delivered")
            assert (r2(got) == D(want)) if isinstance(got, D) else (str(got) == str(want)), (c["name"], field, got)
