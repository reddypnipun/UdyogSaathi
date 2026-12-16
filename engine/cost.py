"""Pricing, traffic light and the single entry point cost_enquiry(). OWNER: Nipun. Day 3 (N3.1-N3.2), Day 4 (N4.2).

Formulas (see docs/CONTRACTS.md):
  C = kg_per_piece * best_landed + conversion + outbound_freight
  W = material*(1+buf_mat) + freight*(1+buf_freight) + conversion + outbound_freight
  floor = W/(1-floor_pct)   (== walk-away, never leaves the system)
  suggested = W/(1-target_pct);  stretch = W/(1-stretch_pct)
  green if W <= p*(1-floor-cushion); amber if W <= p*(1-floor); else red

Rounding: C and W are rounded to the paisa (they are shown to the owner). Prices use that rounded W;
the minimum permissible selling price is rounded UP to the paisa. Demo: W 101.38 -> floor 119.28.
"""
from __future__ import annotations

import math
from datetime import date
from decimal import ROUND_UP, Decimal
from typing import Optional

from engine.freight import all_in_trip
from engine.landed import landed_per_kg
from engine.money import r2
from shared.models import (Basis, CostLine, Enquiry, EnquiryResult, FreightRate, Light, Missing, PricePoint,
                           Rate, Recipe, Settings)

ZERO = Decimal("0")
ONE = Decimal("1")
SUSPICIOUS_DROP = Decimal("0.20")  # N4.2: a rate 20% under the 3-month average is suspicious


def light_for(worst: Decimal, price: Decimal, s: Settings) -> Light:
    if worst <= price * (1 - s.floor_pct - s.cushion_pct):
        return Light.green
    if worst <= price * (1 - s.floor_pct):
        return Light.amber
    return Light.red


def _point(name: str, price: Decimal, worst: Decimal, s: Settings) -> PricePoint:
    if price <= 0:
        raise ValueError(f"price must be above 0, got {price}")
    profit = price - worst
    return PricePoint(name=name, price=r2(price), profit_per_piece=r2(profit),
                      margin_pct=(profit / price).quantize(Decimal("0.0001")), light=light_for(worst, price, s))


def floor_price(worst: Decimal, s: Settings) -> Decimal:
    """Lowest paisa price that actually satisfies the minimum margin."""
    return (worst / (1 - s.floor_pct)).quantize(Decimal("0.01"), rounding=ROUND_UP)


def green_price(worst: Decimal, s: Settings) -> Decimal:
    """Lowest price (to the paisa, rounded UP so it really is green) at which W is green."""
    return (worst / (1 - s.floor_pct - s.cushion_pct)).quantize(Decimal("0.01"), rounding=ROUND_UP)


def _rid(r: Rate) -> str:
    return r.id or r.party_id


def _norm_place(text: str) -> str:
    return " ".join(text.lower().split())


def _route_matches(route_to: str, place_norm: str) -> bool:
    """True when a freight quote's destination is the enquiry place: normalised equality, or the place
    as a whole phrase inside the destination ("Ludhiana" in "Ludhiana unit"). No fuzzy guessing."""
    dest = f" {_norm_place(route_to)} "
    return dest == f" {place_norm} " or f" {place_norm} " in dest


def _order_freight_per_kg(f: FreightRate, total_kg: Decimal) -> Decimal:
    """Freight per kg for a whole order: as many trips as the load needs, divided by the ACTUAL kg moved."""
    trips = Decimal(math.ceil(total_kg / f.capacity_kg))
    return trips * all_in_trip(f) / total_kg


def three_month_average(history: list[dict], material: str) -> Optional[Decimal]:
    """Average of the last 3 monthly averages for a material, or None if there is no history."""
    rows = sorted((h for h in history if h.get("material") == material), key=lambda h: h["month"])[-3:]
    if not rows:
        return None
    return sum((Decimal(str(h["avg_rate_per_kg"])) for h in rows), ZERO) / len(rows)


def is_suspicious(rate: Rate, avg: Optional[Decimal]) -> bool:
    """N4.2: 20% or more under the 3-month average. Flag it; never pick it as best automatically."""
    return avg is not None and rate.rate_per_kg_ex_gst <= avg * (1 - SUSPICIOUS_DROP)


def screen_suspicious(rates: list[Rate], history: list[dict], material: str) -> tuple[list[Rate], list[str]]:
    """N4.2: split out rates 20% or more under the 3-month average. Returns (rates to use, warnings).
    Run this before cost_enquiry when price history is available, so a suspicious rate is never picked as best
    without the owner confirming it. (Kept outside cost_enquiry so its contract signature does not change.)"""
    avg = three_month_average(history, material)
    kept, warnings = [], []
    for r in rates:
        if is_suspicious(r, avg):
            warnings.append(f"check this rate: {_rid(r)} at Rs {r.rate_per_kg_ex_gst}/kg is 20% or more under the "
                            f"3-month average Rs {r2(avg)}/kg; not used until the owner confirms it")
        else:
            kept.append(r)
    return kept, warnings


def _pct(x: Decimal) -> str:
    return f"{(x * 100).normalize():f}%"


def price_moves(history: list[dict], material: str) -> list[dict]:
    """N4.2 price-move alert data: month-on-month change of the average rate, oldest first.
    Each item: {"month", "avg_rate_per_kg", "change_pct"} (change_pct is a fraction, None for the first month)."""
    rows = sorted((h for h in history if h.get("material") == material), key=lambda h: h["month"])
    out, prev = [], None
    for h in rows:
        avg = Decimal(str(h["avg_rate_per_kg"]))
        change = None if prev is None else ((avg - prev) / prev).quantize(Decimal("0.0001"))
        out.append({"month": h["month"], "avg_rate_per_kg": avg, "change_pct": change})
        prev = avg
    return out


def latest_per_supplier(rates: list[Rate]) -> list[Rate]:
    """A supplier's newer quote replaces their older one (same material): latest quoted_on wins, a later entry wins
    a tie. Without this, Sharma's old firm rate would still be costed after his new voice-note rate is confirmed."""
    keep: dict[tuple[str, str], Rate] = {}
    for r in rates:
        k = (r.party_id, r.material.lower())
        if k not in keep or r.quoted_on >= keep[k].quoted_on:
            keep[k] = r
    return [r for r in rates if keep[(r.party_id, r.material.lower())] is r]


def cost_enquiry(enquiry: Enquiry, rates: list[Rate], freight_rates: list[FreightRate],
                 recipe: Recipe, settings: Settings, today: date,
                 supplier_cities: dict[str, str | None] | None = None) -> EnquiryResult | Missing:
    """Cost one enquiry from the rate book. Returns Missing instead of guessing.

    Stale rate = valid_until < today: skipped. Listed in stale_rate_ids (which blocks a quote, G8) only if it would
    have been the best rate; otherwise mentioned in warnings. If every rate is stale, the best stale rate is used so
    the owner still sees a number, and all of them go in stale_rate_ids.
    Suspicious low rates (N4.2) are screened out beforehand with screen_suspicious().
    """
    s = settings
    if enquiry.qty <= 0:
        return Missing(missing=["qty"], reason="quantity must be above 0")
    warnings: list[str] = []
    rates = latest_per_supplier(rates)

    # --- recipe: kg per piece (a draft recipe gets extra wastage)
    kg = recipe.kg_per_piece
    if recipe.confidence == "low":
        kg = kg * (ONE + s.draft_wastage)
        warnings.append(f"draft recipe: {_pct(s.draft_wastage)} extra wastage added")
    total_kg = kg * enquiry.qty

    fresh_freight = [f for f in freight_rates if f.valid_until >= today]
    workshop = _norm_place(s.workshop_city or "")

    def route_cost(origin: str, destination: str) -> tuple[Optional[FreightRate], Optional[Decimal]]:
        matches = [f for f in fresh_freight if _route_matches(f.route_from, origin)
                   and _route_matches(f.route_to, destination)]
        return min(((f, _order_freight_per_kg(f, total_kg)) for f in matches), key=lambda x: x[1]) \
            if matches else (None, None)

    # --- outbound freight: an explicit owner cost takes precedence over a matching route quote.
    if enquiry.freight_payer == "seller":
        if enquiry.outbound_freight_per_piece is not None:
            outbound = enquiry.outbound_freight_per_piece
        else:
            if not workshop:
                return Missing(missing=["outbound_freight_per_piece"])
            if not enquiry.place:
                return Missing(missing=["outbound_freight_per_piece"])
            outbound_tr, outbound_kg = route_cost(workshop, _norm_place(enquiry.place))
            if outbound_tr is None or outbound_kg is None:
                return Missing(missing=["outbound_freight_per_piece"],
                               reason="no current transporter quote from workshop to buyer")
            outbound = outbound_kg * total_kg / enquiry.qty
    else:
        outbound = ZERO

    # --- suppliers: landed cost of every rate for this material
    mine = [r for r in rates if r.material.lower() == recipe.material.lower()]
    if not mine:
        return Missing(missing=["rates"], reason=f"no rate in the rate book for {recipe.material}")
    priced: list[tuple[Rate, Decimal, Optional[FreightRate], Optional[Decimal]]] = []
    missing: set[str] = set()
    for r in mine:
        tr, tr_per_kg = None, None
        if r.basis == Basis.ex_works and r.freight_per_kg is None:
            supplier = _norm_place((supplier_cities or {}).get(r.party_id) or "")
            if not supplier or not workshop:
                missing.add("supplier_city" if not supplier else "workshop_city")
                warnings.append(f"rate {_rid(r)} skipped: supplier or workshop city not given")
                continue
            tr, tr_per_kg = route_cost(supplier, workshop)
            if tr is None:
                missing.add("freight_per_kg")
                warnings.append(f"rate {_rid(r)} skipped: no current inbound route from {supplier} to {workshop}")
                continue
        res = landed_per_kg(r, tr_per_kg)
        if isinstance(res, Missing):
            missing.update(res.missing)
            warnings.append(f"rate {_rid(r)} skipped: missing {', '.join(res.missing)}")
        else:
            priced.append((r, res[0], tr, tr_per_kg))
    priced.sort(key=lambda x: x[1])
    fresh = [(r, v, tr, tr_kg) for r, v, tr, tr_kg in priced if r.valid_until >= today]
    stale = [(r, v, tr, tr_kg) for r, v, tr, tr_kg in priced if r.valid_until < today]

    stale_ids: list[str] = []
    if fresh:
        best, _, best_tr, tr_per_kg = fresh[0]
        stale_ids = [_rid(r) for r, v, _, _ in stale if v < fresh[0][1]]
        other_stale = [_rid(r) for r, v, _, _ in stale if v >= fresh[0][1]]
        if other_stale:
            warnings.append(f"stale rates skipped: {', '.join(other_stale)}")
        if len(fresh) == 1:
            warnings.append("single quote, no comparison")
    elif stale:
        best, _, best_tr, tr_per_kg = stale[0]
        stale_ids = [_rid(r) for r, _, _, _ in stale]
        warnings.append("every rate is stale; ask suppliers for fresh rates before quoting")
    else:
        return Missing(missing=sorted(missing) or ["rates"])

    # --- split the best landed cost into material and freight (they get different buffers)
    landed = landed_per_kg(best, tr_per_kg)
    assert not isinstance(landed, Missing)
    lines = {c.label: c.per_piece for c in landed[1]}
    freight_kg = lines["freight"]
    material_kg = landed[0] - freight_kg
    freight_from_transporter = best.basis == Basis.ex_works and best.freight_per_kg is None
    if best.basis == Basis.ex_works and not freight_from_transporter:
        supplier = _norm_place((supplier_cities or {}).get(best.party_id) or "")
        if supplier and workshop:
            best_tr, tr_per_kg = route_cost(supplier, workshop)

    buf_mat = ZERO if (best.is_firm or not best.is_volatile) else s.buffer_volatile
    buf_fr = (s.buffer_verbal_freight
              if freight_from_transporter and best_tr is not None and best_tr.is_verbal else ZERO)

    mat_pp = kg * material_kg
    fr_pp = kg * freight_kg
    conv = recipe.conversion_cost_per_piece
    expected = r2(mat_pp + fr_pp + conv + outbound)
    worst = r2(mat_pp * (ONE + buf_mat) + fr_pp * (ONE + buf_fr) + conv + outbound)

    # Display split: when GST is in the landed cost (owner said not claimable), show it as its own line
    # so the steel line stays the ex-GST base. The costing maths above is unchanged (mat_pp already
    # includes that GST, and the buffer applies to mat_pp exactly as before).
    gst_kg = lines.get("GST (not claimable)", ZERO)
    gst_pp = kg * gst_kg
    breakdown = [
        CostLine(label=f"steel ({best.party_id}, Rs {best.rate_per_kg_ex_gst}/kg {best.basis.value})",
                 per_piece=r2(mat_pp - gst_pp), buffer_pct=buf_mat),
    ]
    if gst_kg:
        breakdown.append(CostLine(label=f"GST {best.gst_pct}% (not claimable)", per_piece=r2(gst_pp),
                                  buffer_pct=buf_mat))
    breakdown += [
        CostLine(label="inbound freight", per_piece=r2(fr_pp), buffer_pct=buf_fr),
        CostLine(label="conversion", per_piece=r2(conv)),
    ]
    if enquiry.freight_payer == "seller":
        breakdown.append(CostLine(label="outbound freight", per_piece=r2(outbound)))
    breakdown.append(CostLine(label="terms not included", per_piece=ZERO))

    points = [_point("floor", floor_price(worst, s), worst, s),
              _point("suggested", worst / (1 - s.target_pct), worst, s),
              _point("stretch", worst / (1 - s.stretch_pct), worst, s)]
    light_buyer = None
    if enquiry.buyer_price is not None:
        buyer = _point("buyer", enquiry.buyer_price, worst, s)
        points.append(buyer)
        light_buyer = buyer.light

    reasons: list[str] = []
    options: list[str] = []
    if light_buyer in (Light.amber, Light.red):
        biggest = max(breakdown, key=lambda c: c.per_piece)
        reasons.append(f"biggest cost is {biggest.label}: Rs {biggest.per_piece} per piece")
        if buf_mat:
            reasons.append(f"{_pct(buf_mat)} buffer on steel: the rate is not firm and written")
        if buf_fr:
            reasons.append(f"{_pct(buf_fr)} buffer on freight: the freight quote is verbal")
        if light_buyer == Light.red:
            reasons.append("the buyer's price is below the walk-away price")
        options.append(f"Rs {green_price(worst, s)} per piece makes it green")
        if (best.basis == Basis.ex_works and not freight_from_transporter and best_tr is not None
                and tr_per_kg is not None and tr_per_kg < freight_kg):
            options.append(f"switch to the cheapest transporter ({best_tr.party_id}, "
                           f"Rs {r2(tr_per_kg)}/kg instead of Rs {r2(freight_kg)}/kg)")
        if buf_mat:
            options.append(f"ask {best.party_id} for a firm written rate (removes the steel buffer)")
        if buf_fr:
            options.append("ask the transporter for a written freight quote (removes the freight buffer)")

    return EnquiryResult(
        enquiry_id=enquiry.id, expected_cost=expected, worst_cost=worst, breakdown=breakdown,
        best_supplier_id=best.party_id,
        best_transporter_id=best_tr.party_id if (freight_from_transporter and best_tr) else None,
        price_points=points, walk_away=points[0].price, light_at_buyer_price=light_buyer,
        reasons=reasons, options=options, stale_rate_ids=stale_ids, warnings=warnings)


def price_check(result: EnquiryResult, price: Decimal, settings: Settings) -> PricePoint:
    """Profit/margin/light at any price p (dashboard slider + agent tool)."""
    return _point("buyer", Decimal(price), result.worst_cost, settings)


def is_price_allowed(result: EnquiryResult, price: Decimal) -> bool:
    """Guardrail G5: the agent may never draft a quote below the walk-away (floor) price."""
    return Decimal(price) >= result.walk_away
