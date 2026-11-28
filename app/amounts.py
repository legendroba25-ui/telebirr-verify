from decimal import Decimal, InvalidOperation

_CENT = Decimal("0.01")


def to_cents(value) -> int | None:
    """Parse a money value into integer cents, or None if it is not money.

    Everything is compared in cents so 1.77 is always exactly 177 and never
    1.7700000000000002. Values with more than two decimals are rejected rather
    than silently rounded — a receipt never has them.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        text = str(value)
    else:
        text = str(value)
    text = text.replace(",", "").replace("Birr", "").replace("ETB", "").strip()
    if not text:
        return None
    try:
        amount = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite():
        return None
    if amount.as_tuple().exponent < -2:
        return None
    return int((amount * 100).to_integral_value())


def cents_to_amount(cents: int) -> float:
    return float((Decimal(int(cents)) / 100).quantize(_CENT))


def make_unique_amount(base: float, taken: set[float]) -> float:
    """Return the clean round amount. Collisions are fine — the order_ref
    from the user's button click disambiguates."""
    return float(round(float(base), 2))
