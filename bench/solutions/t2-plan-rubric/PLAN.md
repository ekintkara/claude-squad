# Plan: discount codes

## Goal
Support one discount code per cart (SAVE10, FLAT500) as specified in DISCOUNTS.md, without changing receipts that have no code.

## Slices

### Slice 1 - pricing
allowed_paths: pricing.py
- [ ] `apply_discount(total_cents, code)` handles SAVE10 (round half up) and FLAT500 (floor at 0), case-insensitive
- [ ] unknown code raises ValueError

### Slice 2 - receipt
allowed_paths: receipt.py
- [ ] `render(lines, code=None)` prints `Discount: -X.XX` between Items and Total when a code is given
- [ ] receipts without a code are byte-identical to today

## Tests
`python3 -m unittest discover -q` (tests/test_pricing.py, tests/test_receipt.py already describe the behaviour).

## Risks
- Rounding: half-up on integer cents, not banker's rounding.
- Slice 2 imports apply_discount from slice 1: run slice 1 first or stub the import.
