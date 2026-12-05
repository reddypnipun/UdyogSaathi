"""Buyers write "500 steel brackets" or "Steel Bracket"; the recipe book says "steel bracket" (found in a live run)."""
from agent.store import InMemoryStore
from agent.tools.math_tools import find_recipe
from shared.models import Recipe


def _store():
    return InMemoryStore(recipes=[Recipe(product="steel bracket", material="MS angle", kg_per_piece="0.8",
                                         conversion_cost_per_piece="32")])


def test_plural_and_case_find_the_recipe():
    s = _store()
    for name in ["steel bracket", "steel brackets", "Steel Brackets", "  steel   bracket ", "MS brackets",
                 "mild steel bracket"]:
        assert find_recipe(s, name).product == "steel bracket"


def test_unknown_product_still_unknown():
    assert find_recipe(_store(), "steel gate") is None
    assert find_recipe(_store(), "MS gate") is None
