"""Fixed outbound templates. OWNER: Tarang.

Every message to a supplier, transporter or buyer is rendered from one of these, with values
the code supplies. The LLM never writes outbound free text (guardrail G3/G7).
If you use the WhatsApp Cloud API outside the 24h window you need Meta-approved templates
with the same wording; inside the window (test number, demo) plain text is fine.
"""
from __future__ import annotations

from decimal import Decimal

TEMPLATES = {
    "quote_to_buyer": (
        "Namaste {buyer_name} ji. Quotation from {unit_name}:\n"
        "{product} x {qty} pcs @ Rs {price}/pc ({basis}, GST extra).\n"
        "Valid till {valid_until}. Reply YES to confirm the order."
    ),
    "request_rates": (
        "Namaste {party_name} ji. Please share today's rate for {material} ({qty_hint}): "
        "Rs per kg, GST extra or included, delivered or ex-works, valid till which date. Dhanyavaad, {unit_name}."
    ),
    # the same request when no quantity is known: the clause is left out, never filled with a guess
    "request_rates_no_qty": (
        "Namaste {party_name} ji. Please share today's rate for {material}: "
        "Rs per kg, GST extra or included, delivered or ex-works, valid till which date. Dhanyavaad, {unit_name}."
    ),
    "ack_rate": "Dhanyavaad {party_name} ji, rate received. {unit_name}",
}


def render(template_id: str, **values) -> str:
    vals = {k: (f"{v:,.2f}" if isinstance(v, Decimal) else v) for k, v in values.items()}
    return TEMPLATES[template_id].format(**vals)
