"""Market benchmark maths. OWNER: Nipun."""
from decimal import Decimal as D

from engine.market import rs_per_kg
from engine.money import r2
from shared.models import Missing


def test_inr_per_tonne():
    assert rs_per_kg(D("55000"), "T", "INR") == D("55")


def test_usd_per_short_ton_with_fx():
    # 900 USD per short ton at 84 INR/USD = 75600 / 907.18474 kg
    assert r2(rs_per_kg(D("900"), "t", "USD", D("84"))) == D("83.33")


def test_cny_per_tonne_with_fx():
    assert rs_per_kg(D("3500"), "T", "CNY", D("11.5")) == D("40.25")


def test_foreign_currency_without_fx_is_missing_never_guessed():
    out = rs_per_kg(D("900"), "t", "USD")
    assert isinstance(out, Missing) and out.missing == ["inr_per_currency"]


def test_unknown_unit_is_missing():
    assert isinstance(rs_per_kg(D("1"), "bushel", "INR"), Missing)


def test_zero_price_is_missing():
    assert isinstance(rs_per_kg(D("0"), "T", "INR"), Missing)
