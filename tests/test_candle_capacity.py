import unittest

from market_replay.candle_capacity import reconcile
from paper_trading.v2_market import SCALE


def candle(start, close, volume="200"):
    return [start, close, close, close, close, None, volume, int(volume != "0")]


def summary(marked, fees, gross, buys, sells):
    return dict(ending_marked_pl_usd=marked, fees_paid_usd=fees, turnover_usd=gross,
                buys=buys, sells=sells, liquidation_net_pl_usd=marked,
                max_marked_drawdown_pct=0.1, fill_trace_sha256="fixture")


class CandleCapacityTests(unittest.TestCase):
    def test_round_trip_reconciles_cash_fee_and_exposure(self):
        rows = {"X": [candle(0, "10"), candle(300, "12")]}
        fills = [[300, "X", "buy", SCALE, 1000, 5, 0],
                 [600, "X", "sell", SCALE, 1200, 5, 300]]
        r = reconcile(summary(1.9, .10, 22, 1, 1), fills, [0, 300], rows, True, 0)
        self.assertEqual(r["ending_cash_usd"], 10001.90)
        self.assertEqual(r["flat_final_net_usd"], 1.90)
        self.assertEqual(r["terminal_holdings"], {})
        self.assertEqual(r["actual_fees_usd"], .10)
        self.assertAlmostEqual(r["mean_close_exposure_pct"], 100*10/9999.95/2, places=6)
        self.assertEqual(r["largest_fill_pct_of_bar"], .5)

    def test_nonflat_inventory_above_terminal_depth_not_executable(self):
        rows = {"X": [candle(0, "10"), candle(300, "10")]}
        fills = [[0, "X", "buy", SCALE + 1, 1000, 5, 0]]
        r = reconcile(summary(-.05, .05, 10, 1, 0), fills, [0, 300], rows, False, 0)
        self.assertTrue(r["terminal_holdings"]["X"]["exceeds_depth"])
        self.assertEqual(r["fill_asset_bars_above_participation"], 1)
        self.assertIsNone(r["flat_final_net_usd"])
        self.assertEqual(r["ending_inventory_usd"], 10)

    def test_volume_is_measured_in_execution_interval(self):
        rows = {"X": [candle(0, "10", "0"), candle(300, "10", "2000")]}
        result = summary(-.05, .05, 10, 1, 0)
        with self.assertRaisesRegex(ValueError, "sin volumen"):
            reconcile(result, [[300, "X", "buy", SCALE, 1000, 5, 0]], [0, 300], rows, True, 0)
        rows["X"][0] = candle(0, "10", "100")
        with self.assertRaisesRegex(ValueError, "volumen disponible"):
            reconcile(result, [[300, "X", "buy", SCALE, 1000, 5, 0]], [0, 300], rows, True, 0)
        with self.assertRaisesRegex(ValueError, "frontera"):
            reconcile(result, [[0, "X", "buy", SCALE, 1000, 5, 0]], [0, 300], rows, True, 0)

    def test_cannot_reuse_same_bar_sale_proceeds(self):
        rows = {"X": [candle(0, "10000"), candle(300, "10000")],
                "Y": [candle(0, "10000"), candle(300, "10000")]}
        fills = [[300, "X", "buy", SCALE, 1_000_000, 0, 0],
                 [600, "X", "sell", SCALE, 1_000_000, 0, 300],
                 [600, "Y", "buy", SCALE, 1_000_000, 0, 300]]
        with self.assertRaisesRegex(ValueError, "financiada"):
            reconcile(summary(0, 0, 30000, 2, 1), fills, [0, 300], rows, True, 0)

    def test_records_reference_fill_larger_than_entire_market(self):
        rows = {"X": [candle(0, "10", "0.5")]}
        fills = [[0, "X", "buy", SCALE, 1000, 5, 0]]
        r = reconcile(summary(-.05, .05, 10, 1, 0), fills, [0], rows, False, 0)
        self.assertEqual(r["fill_asset_bars_above_entire_volume"], 1)
        self.assertEqual(r["largest_fill_pct_of_bar"], 200)

    def test_inactive_week_finishes_flat_with_no_exposure(self):
        rows = {"X": [candle(0, "10"), candle(300, "12", "0")]}
        r = reconcile(summary(0, 0, 0, 0, 0), [], [0, 300], rows, True, 0)
        self.assertEqual(r["flat_final_net_usd"], 0)
        self.assertEqual(r["ending_cash_usd"], 10000)
        self.assertEqual(r["mean_close_exposure_pct"], 0)


if __name__ == "__main__":
    unittest.main()
