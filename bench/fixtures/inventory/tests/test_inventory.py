import unittest

from inventory import Inventory, OutOfStock


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.inv = Inventory(low_stock_threshold=5)
        self.inv.restock("apple", 10)

    def test_remove_reduces_count(self):
        self.inv.remove("apple", 3)
        self.assertEqual(self.inv.count("apple"), 7)

    def test_remove_more_than_stock_raises_and_keeps_count(self):
        with self.assertRaises(OutOfStock):
            self.inv.remove("apple", 11)
        self.assertEqual(self.inv.count("apple"), 10)

    def test_remove_unknown_sku_raises(self):
        with self.assertRaises(OutOfStock):
            self.inv.remove("pear", 1)

    def test_low_stock_includes_threshold(self):
        self.inv.remove("apple", 5)
        self.assertEqual(self.inv.low_stock(), ["apple"])

    def test_restock_rejects_non_positive(self):
        with self.assertRaises(ValueError):
            self.inv.restock("apple", 0)
