"""M4 Normaliser. OWNER: Nipun. Task N1.4 (Day 1).

normalise(draft) puts every quote on one basis: Rs per kg, GST excluded, ex_works or delivered,
with a validity date. Missing required info -> Missing (never a guess).

Decisions (documented in docs/progress/Nipun.md):
- GST included but no percentage said -> Missing(["gst_pct"]). We do not assume 18%.
- No validity said -> quoted_on + 7 days for material (volatile), + 30 days for freight, validity_assumed=True
  (material only; FreightRate has no such flag).
- Transporter extras (loading/unloading/waiting) not said -> 0. If a transporter says "extra, amount not fixed",
  the extractor cannot express it yet; known gap.
- Supplier loading_charge is not used yet (its unit is ambiguous); known gap, logged.
- is_firm = the quote was written AND gave an explicit validity date.
- confirmed_by_owner is ALWAYS False here. Only the owner's read-back confirmation sets it (G12).
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from shared.models import FreightRate, GstMode, Missing, Party, QuoteDraft, Rate, Unit

MATERIAL_VALIDITY_DAYS = 7
FREIGHT_VALIDITY_DAYS = 30
_PER_KG_DIVISOR = {Unit.kg: Decimal("1"), Unit.tonne: Decimal("1000"), Unit.quintal: Decimal("100")}


def normalise(draft: QuoteDraft, quoted_on: date, party: Party,
              kg_per_piece: Decimal | None = None) -> Rate | FreightRate | Missing:
    if draft.party_kind == "transporter":
        return _freight(draft, quoted_on, party)
    return _material(draft, quoted_on, party, kg_per_piece)


def _material(d: QuoteDraft, quoted_on: date, party: Party, kg_per_piece) -> Rate | Missing:
    missing: list[str] = []
    if not d.material:
        missing.append("material")
    if d.rate is None:
        missing.append("rate")
    elif Decimal(d.rate) <= 0:
        return Missing(missing=["rate"], reason="rate must be a positive number")
    if d.unit is None or d.unit == Unit.trip:
        missing.append("unit")
    elif d.unit == Unit.piece and not kg_per_piece:
        missing.append("kg_per_piece")
    if d.gst_mode == GstMode.unknown:
        missing.append("gst_mode")
    elif d.gst_mode == GstMode.included and d.gst_pct is None:
        missing.append("gst_pct")
    if d.basis is None:
        missing.append("basis")
    if missing:
        return Missing(missing=missing)

    rate = Decimal(d.rate)
    if d.unit == Unit.piece:
        per_kg = rate / Decimal(kg_per_piece)
    else:
        per_kg = rate / _PER_KG_DIVISOR[d.unit]
    if d.gst_mode == GstMode.included:
        per_kg = per_kg / (Decimal("1") + Decimal(d.gst_pct) / Decimal("100"))

    valid_until = d.valid_until or quoted_on + timedelta(days=MATERIAL_VALIDITY_DAYS)
    # Keep the quoted specification in the comparable material key. Every normalized rate uses Rs/kg;
    # a recipe must name the same specified material before this rate can be used in costing.
    material = d.material.strip()
    for detail in (d.grade, d.size):
        if detail and detail.strip() and detail.strip().casefold() not in material.casefold().split():
            material += " " + detail.strip()
    return Rate(
        party_id=party.id,
        material=material,
        rate_per_kg_ex_gst=per_kg,
        gst_pct=d.gst_pct,
        # Recoverability is the OWNER's tax choice, not something the quote says: a freshly read rate
        # keeps the model default (claimable) until the owner sets it explicitly via the guarded
        # gst-treatment correction (POST /rates/{id}/gst-treatment), which returns the previous value.
        # The rate book always shows the GST amount and gross landed cost either way, so the default
        # is visible, never silent.
        basis=d.basis,
        terms_days=d.payment_terms_days,
        quoted_on=quoted_on,
        valid_until=valid_until,
        validity_assumed=d.valid_until is None,
        is_firm=bool(d.is_written and d.valid_until is not None),
        is_volatile=True,
        confirmed_by_owner=False,
        raw_input_id=d.raw_input_id,
    )


def _freight(d: QuoteDraft, quoted_on: date, party: Party) -> FreightRate | Missing:
    missing: list[str] = []
    if d.rate is None:
        missing.append("rate")
    elif Decimal(d.rate) <= 0:
        return Missing(missing=["rate"], reason="rate must be a positive number")
    if d.unit not in (None, Unit.trip):
        missing.append("unit")  # we only cost per-trip freight in the hackathon
    if not d.route_from:
        missing.append("route_from")
    if not d.route_to:
        missing.append("route_to")
    if d.truck_capacity_kg is None:
        missing.append("truck_capacity_kg")
    if missing:
        return Missing(missing=missing)
    zero = Decimal("0")
    return FreightRate(
        party_id=party.id,
        route_from=d.route_from.strip(),
        route_to=d.route_to.strip(),
        trip_rate=Decimal(d.rate),
        loading=Decimal(d.loading_charge) if d.loading_charge is not None else zero,
        unloading=Decimal(d.unloading_charge) if d.unloading_charge is not None else zero,
        waiting=Decimal(d.waiting_charge) if d.waiting_charge is not None else zero,
        capacity_kg=Decimal(d.truck_capacity_kg),
        is_verbal=not d.is_written,
        quoted_on=quoted_on,
        valid_until=d.valid_until or quoted_on + timedelta(days=FREIGHT_VALIDITY_DAYS),
        confirmed_by_owner=False,
        raw_input_id=d.raw_input_id,
    )
