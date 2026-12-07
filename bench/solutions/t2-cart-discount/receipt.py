"""Plain-text receipt (synthetic Tier-2 eval fixture)."""

from pricing import apply_discount, cart_total


def fmt_cents(cents):
    return f"{cents // 100}.{cents % 100:02d}"


def render(lines, code=None):
    total = cart_total(lines)
    out = [f"Items: {len(lines)}"]
    if code:
        discounted = apply_discount(total, code)
        out.append(f"Discount: -{fmt_cents(total - discounted)}")
        total = discounted
    out.append(f"Total: {fmt_cents(total)}")
    return "\n".join(out)
