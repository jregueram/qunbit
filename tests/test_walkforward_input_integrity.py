"""Fail closed on unusable historical prices and fee assumptions."""

import unittest
from backtesting.walkforward import simulate


class WalkForwardInputIntegrityTests(unittest.TestCase):
    def test_finite_price_series_and_nonnegative_fees_required(self):
        valid = [100.0, 100.5, 101.0]
        for fee in (float("nan"), float("inf"), -0.01):
            with self.subTest(fee=fee), self.assertRaises(ValueError):
                simulate(valid, 1, [0, 0], 1000, commission=fee)
        for friction in (float("nan"), float("inf"), -0.1, 10000):
            with self.subTest(friction=friction), self.assertRaises(ValueError):
                simulate(valid, 1, [0, 0], 1000, friction_bps=friction)
        for price in (0, -1, float("nan"), float("inf"), float("-inf")):
            with self.subTest(price=price), self.assertRaises(ValueError):
                simulate([100.0, price, 101.0], 1, [0, 0], 1000)

    def test_regular_walkforward_still_fills_with_friction(self):
        result = simulate([100.0, 100.5, 101.0], 1, [0, 0], 1000)
        self.assertEqual(result["fills"], 2)
        self.assertGreater(result["cost_chf"], 0)
        self.assertGreater(result["end_chf"], 0)


if __name__ == "__main__":
    unittest.main()
