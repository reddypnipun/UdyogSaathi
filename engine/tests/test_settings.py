"""N3.4 settings validation. OWNER: Nipun."""
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from shared.models import Settings


def test_defaults_are_valid():
    Settings()


@pytest.mark.parametrize("field,value", [
    ("floor_pct", "-0.01"), ("floor_pct", "0.61"),
    ("cushion_pct", "0.11"),
    ("buffer_volatile", "0.21"), ("buffer_verbal_freight", "-0.01"), ("draft_wastage", "0.25"),
])
def test_out_of_range_is_rejected(field, value):
    with pytest.raises(ValidationError, match=field):
        Settings(**{field: D(value)})


@pytest.mark.parametrize("field,value", [("floor_pct", "0"), ("floor_pct", "0.18"), ("cushion_pct", "0.10"),
                                         ("buffer_volatile", "0.20")])
def test_edges_are_allowed(field, value):
    Settings(**{field: D(value)})


def test_target_must_be_above_floor():
    with pytest.raises(ValidationError, match="target_pct"):
        Settings(floor_pct=D("0.20"), target_pct=D("0.20"))


def test_stretch_must_be_above_target():
    with pytest.raises(ValidationError, match="stretch_pct"):
        Settings(target_pct=D("0.25"), stretch_pct=D("0.25"))


def test_put_settings_returns_422_with_a_readable_message():
    from api.main import app
    c = TestClient(app)
    good = c.get("/settings").json()
    bad = {**good, "floor_pct": "0.70"}
    r = c.put("/settings", json=bad)
    assert r.status_code == 422
    assert "floor_pct must be between 0 and 60%" in r.text
    assert c.get("/settings").json()["floor_pct"] == good["floor_pct"]  # unchanged
