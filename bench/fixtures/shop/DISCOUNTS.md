# Discount codes (feature request)

Customers can enter one discount code at checkout.

| code     | effect                       |
|----------|------------------------------|
| SAVE10   | 10 % off the cart total      |
| FLAT500  | 5.00 off, never below 0.00   |

* Unknown codes raise `ValueError`. Codes are case-insensitive.
* Percent discounts round half up to whole cents.
* `pricing.apply_discount(total_cents, code)` returns the discounted total in cents.
* `receipt.render(lines, code=None)` adds a `Discount: -X.XX` line between `Items` and `Total` when a code is given,
  and `Total` shows the discounted amount. Without a code the receipt is unchanged.
