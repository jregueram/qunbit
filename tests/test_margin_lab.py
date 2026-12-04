import unittest
from digital_twin.margin import Tick, demo, margin_path, microcapital


class MarginLabTests(unittest.TestCase):
    def test_gap_and_delayed_forced_exit(self):
        scenario = demo()["margin"]
        self.assertEqual(scenario["status"], "liquidated")
        self.assertTrue(scenario["marks"][1]["liquidation_required"])
        self.assertGreater(scenario["marks"][-1]["funding_cents"], 0)
        self.assertEqual(scenario["exit_price"], 699)
        self.assertGreater(scenario["deficit_cents"], 0)
        self.assertLess(scenario["net_pnl_cents"], -9500)

    def test_short_margin_and_no_liquidity(self):
        ticks = [Tick(0, 100, 100, 20), Tick(86400, 190, 191, 0)]
        self.assertEqual(
            margin_path(ticks, collateral=20, contracts=-10)["reason"], "initial_margin"
        )
        scenario = margin_path(ticks, collateral=300, contracts=-10)
        self.assertEqual(scenario["status"], "liquidation_pending")
        self.assertNotIn("cash_cents", scenario)
        closed = margin_path(
            ticks + [Tick(86401, 189, 191, 10)], collateral=300, contracts=-10
        )
        self.assertEqual(closed["exit_price"], 192)

    def test_liquidation_latched_on_recovery(self):
        ticks = [Tick(0, 100, 100, 10), Tick(1, 1, 3, 0), Tick(2, 100, 100, 10)]
        result = margin_path(ticks, collateral=300, contracts=10)
        self.assertEqual((result["status"], result["exit_price"]), ("liquidated", 99))

    def test_small_capital_fee_hurdle(self):
        micro = demo()["microcapital"]
        self.assertEqual((micro["cost_cents"], micro["break_even_bps"]), (52, 208))
        self.assertFalse(micro["covers_costs"])
        self.assertTrue(micro["funded_with_cost_reserve"])
        with self.assertRaises(ValueError):
            microcapital(
                cash_cents=0,
                notional_cents=0,
                roundtrip_fixed_cents=0,
                roundtrip_bps=1,
                target_bps=1,
            )
