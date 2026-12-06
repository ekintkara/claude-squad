import unittest
import calc


class CalcTests(unittest.TestCase):
    def test_divide(self):
        self.assertEqual(calc.divide(6, 3), 2)

    def test_divide_by_zero_raises_value_error(self):
        with self.assertRaises(ValueError):
            calc.divide(1, 0)

    def test_average_empty_returns_zero(self):
        self.assertEqual(calc.average([]), 0)

    def test_average(self):
        self.assertEqual(calc.average([2, 4]), 3)
