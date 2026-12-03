"""Deterministic cost engine. OWNER: Nipun.

AI reads, code calculates. Nothing in this package calls an LLM.
Public API (what agent/tools/math_tools.py imports):
    normalise(draft, quoted_on, party) -> Rate | FreightRate | Missing
    cost_enquiry(enquiry, rates, freight_rates, recipe, settings, today) -> EnquiryResult | Missing
    price_check(result, price, settings) -> PricePoint
    is_price_allowed(result, price) -> bool          (used by guardrail G5)
"""
from engine.normalise import normalise  # noqa: F401
from engine.cost import cost_enquiry, price_check, is_price_allowed  # noqa: F401
