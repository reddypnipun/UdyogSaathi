"""Math tools: thin wrappers over the deterministic engine. OWNER: Nipun.
The model gets numbers FROM here; it never computes them.
"""
from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel

from agent.registry import ToolContext, ToolSpec
from shared.models import Missing, ToolResult


class CostIn(BaseModel):
    enquiry_id: str


class PriceIn(BaseModel):
    enquiry_id: str
    price_per_piece: Decimal


def _product_names(product: str) -> list[str]:
    """Names to try for a recipe: as written, then tidied, then singular ("Steel Brackets" -> "steel bracket").
    Buyers write plurals and capitals; the recipe book has one name per product."""
    tidy = " ".join(product.split()).lower()
    bases = [tidy]
    for short in ("ms ", "mild steel "):  # "MS bracket" = mild steel bracket = the recipe "steel bracket"
        if tidy.startswith(short):
            bases.append("steel " + tidy[len(short):])
    names = [product]
    for base in bases:
        names.append(base)
        if base.endswith("es"):
            names.append(base[:-2])
        if base.endswith("s"):
            names.append(base[:-1])
    return list(dict.fromkeys(names))


def find_recipe(store, product: str):
    for name in _product_names(product):
        if recipe := store.recipe_for(name):
            return recipe
    return None


def cost_enquiry_tool(args: CostIn, ctx: ToolContext) -> ToolResult:
    from engine import cost_enquiry
    s = ctx.store
    e = s.get_enquiry(args.enquiry_id)
    if not e:
        return ToolResult(ok=False, error="unknown enquiry")
    recipe = find_recipe(s, e.product)
    if not recipe:
        return ToolResult(ok=False, error=f"no recipe for {e.product}", ask_owner=f"How much material per {e.product}?")
    from engine.cost import screen_suspicious
    rates = s.rates_for(recipe.material)
    # N4.2: if the store keeps monthly price history (optional, not in the AgentStore protocol yet),
    # a rate 20% under the 3-month average is set aside and the owner is asked to check it.
    history_fn = getattr(s, "price_history", None)
    flagged: list[str] = []
    if callable(history_fn):
        rates, flagged = screen_suspicious(rates, history_fn(), recipe.material)
    out = cost_enquiry(e, rates, s.freight_rates(), recipe, s.settings(), ctx.event.created_at.date())
    if isinstance(out, Missing):
        return ToolResult(ok=False, error="missing: " + ", ".join(out.missing))
    out.warnings = flagged + out.warnings
    s.save_result(out)
    return ToolResult(ok=True, data=out.model_dump(mode="json"))


def price_check_tool(args: PriceIn, ctx: ToolContext) -> ToolResult:
    from engine import price_check
    r = ctx.store.get_result(args.enquiry_id)
    if not r:
        return ToolResult(ok=False, error="run cost_enquiry first")
    return ToolResult(ok=True, data=price_check(r, args.price_per_piece, ctx.store.settings()).model_dump(mode="json"))


def register(reg) -> None:
    reg.register(ToolSpec("cost_enquiry", "Cost an enquiry from the confirmed rate book: expected and worst-case cost "
        "per piece, breakdown, best supplier and transporter, floor/suggested/stretch prices, light at the buyer's "
        "price, reasons, options, stale rates. All numbers are computed in tested code.", CostIn, cost_enquiry_tool,
        owner="Nipun"))
    reg.register(ToolSpec("price_check", "Profit, margin and green/amber/red at any price per piece for an enquiry "
        "that was already costed.", PriceIn, price_check_tool, owner="Nipun"))
