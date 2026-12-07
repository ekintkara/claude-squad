import unittest

import pricing


class PricingTests(unittest.TestCase):
    def test_cart_total(self):
        self.assertEqual(pricing.cart_total([(250, 2), (100, 1)]), 600)

    def test_percent_code_rounds_half_up(self):
        self.assertEqual(pricing.apply_discount(1005, "SAVE10"), 904)

    def test_code_is_case_insensitive(self):
        self.assertEqual(pricing.apply_discount(1000, "save10"), 900)

    def test_flat_code_never_negative(self):
        self.assertEqual(pricing.apply_discount(300, "FLAT500"), 0)
        self.assertEqual(pricing.apply_discount(1500, "FLAT500"), 1000)

    def test_unknown_code_raises(self):
        with self.assertRaises(ValueError):
            pricing.apply_discount(1000, "BOGUS")
