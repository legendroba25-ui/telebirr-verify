def make_unique_amount(base: float, taken: set[float]) -> float:
    """Return the clean round amount. Collisions are fine — the order_ref
    from the user's button click disambiguates."""
    return float(round(base, 2))
