import unittest

import receipt


class ReceiptTests(unittest.TestCase):
    LINES = [(250, 2), (500, 1)]

    def test_plain_receipt_unchanged(self):
        self.assertEqual(receipt.render(self.LINES), "Items: 2\nTotal: 10.00")

    def test_receipt_with_discount_line(self):
        self.assertEqual(receipt.render(self.LINES, code="SAVE10"), "Items: 2\nDiscount: -1.00\nTotal: 9.00")

    def test_receipt_with_flat_code(self):
        self.assertEqual(receipt.render([(300, 1)], code="flat500"), "Items: 1\nDiscount: -3.00\nTotal: 0.00")
