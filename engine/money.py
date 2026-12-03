from decimal import Decimal, ROUND_HALF_UP

TWO = Decimal("0.01")


def r2(x: Decimal) -> Decimal:
    """Round money ONLY at the end of a calculation."""
    return Decimal(x).quantize(TWO, rounding=ROUND_HALF_UP)
