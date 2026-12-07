"""Cart pricing (synthetic Tier-2 eval fixture). Amounts are integer cents."""


def line_total(unit_cents, qty):
    return unit_cents * qty


def cart_total(lines):
    """lines: list of (unit_cents, qty)."""
    return sum(line_total(u, q) for u, q in lines)
