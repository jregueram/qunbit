from pathlib import Path
import tempfile
import unittest

import numpy as np

from qunbit_extension.adaptive_control import (
    check_dynamic_feasibility, make_algorithm_broker,
    optimize_dynamic_allocation, plan_dynamic_rebalance,
)
from qunbit_extension.contracts import CostModel, Instrument, Order, PaperRiskLimits, Quote


def at(minute):
    return f"2024-01-01T10:{minute:02}:00+00:00"


def quote(minute, price=10.0, size=1000.0):
    return Quote("TEST", at(minute), price, price, size, size)


class DynamicAllocationTests(unittest.TestCase):
    def test_strong_edge_can_invest_all_equity_in_one_asset(self):
        result = optimize_dynamic_allocation([0.1, -0.02], np.diag([0.001, 0.002]))
        self.assertGreater(result["weights"][0], 0.999999)
        self.assertLess(result["cash_weight"], 1e-6)
        self.assertIsNone(result["strategic_caps"])
        self.assertTrue(check_dynamic_feasibility(result["weights"], result["cash_weight"],
                                                 equity=100, data_age_seconds=0)["allowed"])

    def test_low_edge_prefers_cash_after_turnover_costs(self):
        result = optimize_dynamic_allocation([0.0001, -0.02], np.diag([0.001, 0.002]), fee_bps=20)
        np.testing.assert_allclose(result["weights"], [0, 0], atol=1e-8)
        self.assertAlmostEqual(result["cash_weight"], 1)

    def test_interior_solution_has_analytical_mean_variance_weight(self):
        # max mu*w - lambda*variance*w^2 has w=mu/(2*lambda*variance).
        result = optimize_dynamic_allocation([0.04], [[0.01]], risk_aversion=5)
        self.assertAlmostEqual(result["weights"][0], 0.4, places=6)
        self.assertAlmostEqual(result["cash_weight"], 0.6, places=6)

    def test_turnover_charges_risky_trade_once_and_preserves_no_trade_region(self):
        result = optimize_dynamic_allocation([0.01], [[0.002]], previous_weights=[0.6],
                                               fee_bps=100, risk_aversion=5)
        self.assertAlmostEqual(result["weights"][0], 0.6, places=6)
        self.assertAlmostEqual(result["estimated_cost_fraction"], 0, places=8)
        full = optimize_dynamic_allocation([0.1], [[0.0]], fee_bps=100, risk_aversion=0)
        self.assertAlmostEqual(full["estimated_cost_fraction"], 0.01, places=8)
        self.assertAlmostEqual(full["expected_return_net"], 0.09, places=8)

    def test_positive_cash_rate_and_invalid_inputs(self):
        result = optimize_dynamic_allocation([0.01], [[0.001]], cash_rate=0.02)
        self.assertAlmostEqual(result["cash_weight"], 1)
        for mu, cov, options in [
            ([float("nan")], [[1]], {}),
            ([1], [[-1]], {}),
            ([1], [[1]], {"previous_weights": [1.01]}),
            ([1], [[1]], {"risk_aversion": -1}),
        ]:
            with self.assertRaises(ValueError):
                optimize_dynamic_allocation(mu, cov, **options)

    def test_feasibility_is_not_a_drawdown_or_reserve_rule(self):
        for equity in (100, 1, 0.01):
            self.assertTrue(check_dynamic_feasibility([1.0], 0, equity=equity,
                                                     data_age_seconds=1)["allowed"])
        self.assertTrue(check_dynamic_feasibility([0.0], 1, equity=100,
                                                  data_age_seconds=0)["allowed"])
        for kwargs in ({"data_age_seconds": None}, {"data_age_seconds": float("nan")},
                       {"data_age_seconds": -1}, {"data_age_seconds": 61},
                       {"owner_stop": True}, {"equity": 0}):
            args = {"equity": 100, "data_age_seconds": 0, **kwargs}
            self.assertFalse(check_dynamic_feasibility([0.9], 0.1, **args)["allowed"])
        self.assertFalse(check_dynamic_feasibility([1.1], -0.1, equity=100,
                                                   data_age_seconds=0)["allowed"])

    def test_full_allocation_plan_preserves_cash_including_fees(self):
        plan = plan_dynamic_rebalance([0], [1], 100, fee_bps=100)
        self.assertAlmostEqual(plan["trade_notionals"][0], 100 / 1.01)
        self.assertAlmostEqual(plan["post_cash"], 0, places=8)
        self.assertAlmostEqual(plan["post_equity"] + plan["cost"], 100)
        self.assertEqual(plan["buy_indices"], [0])
        self.assertIsNone(plan["strategic_caps"])


class AlgorithmBrokerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "paper.sqlite"
        self.broker = make_algorithm_broker(self.path, costs=CostModel(0, 0, 0))
        self.broker.register_instrument(Instrument("TEST", quantity_step=0.1, min_quantity=0.1))

    def tearDown(self):
        self.broker.close()
        self.temp.cleanup()

    def test_buy_ninety_percent_and_sell_all_inventory(self):
        result = self.broker.submit(Order("buy", "TEST", "buy", 9, at(0)), quote(0))
        self.assertEqual(result["status"], "accepted")
        fill = self.broker.on_quote(quote(1))[0]
        self.assertEqual(fill["quantity"], 9)
        state = self.broker.snapshot()
        self.assertAlmostEqual(state["cash"], 10)
        self.assertAlmostEqual(state["gross_exposure"] / state["equity"], 0.9)
        self.assertFalse(state["stopped"])
        result = self.broker.submit(Order("sell", "TEST", "sell", 9, at(1)), quote(1))
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(self.broker.on_quote(quote(2))[0]["quantity"], 9)
        self.assertEqual(self.broker.snapshot()["positions"], [])
        self.assertAlmostEqual(self.broker.snapshot()["cash"], 100)

    def test_full_cash_allocation_has_no_reserve(self):
        result = self.broker.submit(Order("all", "TEST", "buy", 10, at(0)), quote(0))
        self.assertEqual(result["status"], "accepted")
        self.broker.on_quote(quote(1))
        self.assertAlmostEqual(self.broker.snapshot()["cash"], 0)
        self.assertFalse(self.broker.snapshot()["stopped"])

    def test_drawdown_does_not_create_fixed_strategy_stop(self):
        self.broker.submit(Order("entry", "TEST", "buy", 9, at(0)), quote(0))
        self.broker.on_quote(quote(1))
        self.broker.on_quote(quote(2, 4))
        self.assertAlmostEqual(self.broker.snapshot()["equity"], 46)
        self.assertFalse(self.broker.snapshot()["stopped"])
        result = self.broker.submit(Order("add", "TEST", "buy", 1, at(2)), quote(2, 4))
        self.assertEqual(result["status"], "accepted")

    def test_actual_book_depth_remains_and_duplicate_quote_cannot_refill(self):
        self.broker.submit(Order("entry", "TEST", "buy", 9, at(0)), quote(0))
        self.assertEqual(self.broker.on_quote(quote(1, size=2))[0]["quantity"], 2)
        self.assertEqual(self.broker.on_quote(quote(1, size=2)), [])
        self.assertEqual(self.broker.on_quote(quote(2, size=7))[0]["quantity"], 7)
        self.assertEqual(self.broker.orders()[0]["status"], "filled")

    def test_affordability_short_unknown_quote_staleness_and_owner_stop(self):
        result = self.broker.submit(Order("too_much", "TEST", "buy", 11, at(0)), quote(0))
        self.assertEqual(result["status"], "rejected")
        self.assertIn("cash", result["reason"].lower())
        self.assertEqual(self.broker.submit(Order("short", "TEST", "sell", 1, at(0)), quote(0))["status"], "rejected")
        with self.assertRaises(ValueError):
            Quote("TEST", at(0), float("nan"), 10, 1, 1)
        with self.assertRaises(ValueError):
            self.broker.submit(Order("stale", "TEST", "buy", 1, at(2)), quote(0))
        self.broker.stop("owner request")
        self.assertEqual(self.broker.submit(Order("stopped", "TEST", "buy", 1, at(2)), quote(2))["status"], "rejected")

    def test_fee_must_fit_capital_even_without_notional_caps(self):
        self.broker.close()
        self.broker = make_algorithm_broker(self.path, account_id="with_fees", costs=CostModel(10, 0, 0))
        result = self.broker.submit(Order("costly", "TEST", "buy", 10, at(0)), quote(0))
        self.assertEqual(result["status"], "rejected")
        self.assertIn("cash", result["reason"].lower())
        self.assertEqual(self.broker.submit(Order("fits", "TEST", "buy", 9.9, at(0)), quote(0))["status"], "accepted")
        self.broker.on_quote(quote(1))
        self.assertAlmostEqual(self.broker.snapshot()["cash"], 0.901)

    def test_caps_none_restart_and_fencing_remain(self):
        for name in ("max_order_notional", "max_symbol_weight", "max_drawdown", "max_daily_loss", "max_spread_bps"):
            self.assertIsNone(getattr(self.broker.limits, name))
        self.assertEqual(self.broker.limits.max_participation, 1)
        with self.assertRaises(RuntimeError):
            make_algorithm_broker(self.path, costs=CostModel(0, 0, 0))
        self.broker.close()
        self.broker = make_algorithm_broker(self.path, costs=CostModel(0, 0, 0))
        self.assertIsNone(self.broker.limits.max_symbol_weight)
        self.assertEqual(PaperRiskLimits().max_symbol_weight, 0.5)

    def test_optional_caps_accept_none_but_reject_invalid_enabled_values(self):
        for name in ("max_order_notional", "max_symbol_weight", "max_drawdown", "max_daily_loss", "max_spread_bps"):
            self.assertIsNone(getattr(PaperRiskLimits(**{name: None}), name))
            with self.assertRaises(ValueError):
                PaperRiskLimits(**{name: float("nan")})


if __name__ == "__main__":
    unittest.main()
