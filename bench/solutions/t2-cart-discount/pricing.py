"""Cart pricing (synthetic Tier-2 eval fixture). Amounts are integer cents."""

PERCENT = {"SAVE10": 10}
FLAT = {"FLAT500": 500}


def line_total(unit_cents, qty):
    return unit_cents * qty


def cart_total(lines):
    """lines: list of (unit_cents, qty)."""
    return sum(line_total(u, q) for u, q in lines)


def apply_discount(total_cents, code):
    c = (code or "").upper()
    if c in PERCENT:
        off = (total_cents * PERCENT[c] * 2 + 100) // 200  # round half up
        return total_cents - off
    if c in FLAT:
        return max(0, total_cents - FLAT[c])
    raise ValueError(f"unknown discount code {code!r}")
