"""Plain-text receipt (synthetic Tier-2 eval fixture)."""

from pricing import cart_total


def fmt_cents(cents):
    return f"{cents // 100}.{cents % 100:02d}"


def render(lines):
    total = cart_total(lines)
    return "\n".join([f"Items: {len(lines)}", f"Total: {fmt_cents(total)}"])
