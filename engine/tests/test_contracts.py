"""N1.3 contract guard. OWNER: Nipun.

Keeps the three sources of truth in step, so the freeze holds:
  docs/CONTRACTS.md  <->  shared/models.py  <->  engine/seed/steel_brackets.json  <->  engine public API.
If one of these fails, someone changed a contract without the `contract` PR (see CLAUDE.md rule 3).
"""
from __future__ import annotations

import inspect
import json
import re
from decimal import Decimal
from pathlib import Path

import pytest

import engine
import shared.models as m

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = (ROOT / "docs" / "CONTRACTS.md").read_text(encoding="utf-8")
SEED = json.loads((ROOT / "engine" / "seed" / "steel_brackets.json").read_text(encoding="utf-8"))


def _clean(row: dict) -> dict:
    return {k: v for k, v in row.items() if not k.startswith("_")}


def _models_section() -> str:
    return CONTRACTS.split("## 1.")[1].split("## 2.")[0]


def test_every_model_named_in_contracts_exists():
    names = re.findall(r"`([A-Z][A-Za-z]+)`", _models_section())
    assert len(names) >= 20, names
    missing = [n for n in names if not hasattr(m, n)]
    assert missing == [], f"CONTRACTS.md names models that shared/models.py lacks: {missing}"


def test_every_model_in_models_py_is_documented():
    documented = set(re.findall(r"`([A-Z][A-Za-z]+)`", _models_section()))
    # enums that are plain value lists are allowed to be undocumented; BaseModels are not
    undocumented = sorted(
        name for name, obj in vars(m).items()
        if inspect.isclass(obj) and issubclass(obj, m.BaseModel) and obj is not m.BaseModel
        and obj.__module__ == m.__name__ and name not in documented
    )
    assert undocumented == [], f"models missing from docs/CONTRACTS.md section 1: {undocumented}"


def test_money_and_weight_fields_are_decimal_never_float():
    floats = []
    for name, obj in vars(m).items():
        if inspect.isclass(obj) and issubclass(obj, m.BaseModel) and obj.__module__ == m.__name__:
            for field, info in obj.model_fields.items():
                if "float" in repr(info.annotation):
                    floats.append(f"{name}.{field}")
    assert floats == []


def test_seed_loads_into_models():
    s = m.Settings(**SEED["settings"])
    assert s.floor_pct == Decimal("0.15") and s.cushion_pct == Decimal("0.02")
    parties = [m.Party(**_clean(p)) for p in SEED["parties"]]
    assert {p.type for p in parties} >= {m.PartyType.supplier, m.PartyType.transporter, m.PartyType.buyer}
    ids = {p.id for p in parties}
    for r in SEED["rates"]:
        rate = m.Rate(**_clean(r))
        assert rate.party_id in ids
    for f in SEED["freight_rates"]:
        fr = m.FreightRate(**_clean(f))
        assert fr.party_id in ids
    recipes = [m.Recipe(**r) for r in SEED["recipes"]]
    assert recipes and all(r.kg_per_piece > 0 for r in recipes)
    for d in SEED["deliveries"]:
        assert m.Delivery(**_clean(d)).party_id in ids


def test_seed_loads_into_inmemory_store():
    from api.deps import _seeded_store
    store = _seeded_store()
    assert store.recipe_for("steel bracket") is not None
    assert store.freight_rates()


@pytest.mark.parametrize("fn, params", [
    ("normalise", ["draft", "quoted_on", "party", "kg_per_piece"]),
    ("cost_enquiry", ["enquiry", "rates", "freight_rates", "recipe", "settings", "today", "supplier_cities"]),
    ("price_check", ["result", "price", "settings"]),
    ("is_price_allowed", ["result", "price"]),
])
def test_engine_public_api_matches_contracts(fn, params):
    assert fn in CONTRACTS
    got = list(inspect.signature(getattr(engine, fn)).parameters)
    assert got == params, f"engine.{fn} signature drifted from docs/CONTRACTS.md: {got}"


# ---------------------------------------------------------------- web/mock files (contract with web/)
MOCK = ROOT / "web" / "mock"


def _mock(name):
    return json.loads((MOCK / name).read_text(encoding="utf-8"))


def test_every_mock_file_matches_the_models():
    """Each web/mock/*.json has the shape the API serves. Added 2026-12-06: runs, owner_outbox, parties, settings,
    price_point (Priyanshu's contract request, decided by Nipun in docs/contracts/CHANGELOG.md)."""
    for r in _mock("runs.json"):
        m.AgentRun(**r)
    for s in _mock("run_steps.json"):
        m.AgentStep(**s)
    for a in _mock("approvals.json"):
        m.ApprovalRequest(**a)
    for p in _mock("parties.json"):
        assert "phone" not in p  # the API never sends phone numbers to the dashboard
        m.Party(**p, phone="0")
    m.Settings(**_mock("settings.json"))
    m.PricePoint(**_mock("price_point.json"))
    m.EnquiryResult(**_mock("enquiry_result.json"))
    assert all(isinstance(t, str) and t for t in _mock("owner_outbox.json"))
    for row in _mock("rates.json"):
        assert {"party_name", "landed_per_kg", "reliability", "stale", "rejected_by_owner"} <= set(row)
        assert not (row["confirmed_by_owner"] and row["rejected_by_owner"])  # one owner decision at most
    assert m.Settings(**_mock("settings.json")).owner_phone == ""  # never a real number in a mock


def test_rate_decision_fields_are_in_the_models():
    for model in (m.Rate, m.FreightRate):
        assert model.model_fields["rejected_by_owner"].default is False
        assert model.model_fields["confirmed_by_owner"].default is False


def test_price_point_mock_is_what_the_engine_says():
    res = m.EnquiryResult(**_mock("enquiry_result.json"))
    want = engine.price_check(res, Decimal("120"), m.Settings(**_mock("settings.json")))
    assert want.model_dump(mode="json") == _mock("price_point.json")
