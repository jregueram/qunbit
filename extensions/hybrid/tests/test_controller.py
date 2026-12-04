from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import numpy as np
import pandas as pd

from qunbit_extension.adaptive_control import make_algorithm_broker
from qunbit_extension.contracts import CostModel, Instrument, Order, Quote
from qunbit_extension.controller import AlgorithmPaperController
from qunbit_extension.hybrid import HybridConfig, HybridInvestmentAlgorithm


BASE = pd.Timestamp("2024-06-01T10:00:00Z")


def at(minute):
    return (BASE + pd.Timedelta(minutes=minute)).isoformat()


def quote(symbol, minute, *, size=1000, spread=0):
    mid = 10.0 if symbol == "A" else 20.0
    return Quote(symbol, at(minute), mid - spread / 2, mid + spread / 2, size, size)


def history():
    t = np.arange(-59, 1)
    return pd.DataFrame({"A": 10 * np.exp(.002 * t), "B": 20 * np.exp(-.001 * t)},
                        index=pd.date_range(end=BASE, periods=60, freq="D"))


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "paper.sqlite"
        self.broker = make_algorithm_broker(self.path, costs=CostModel(0, 0, 0))
        self.instruments = [Instrument(s, quantity_step=.001, min_quantity=.001) for s in ("A", "B")]
        self.controller = self.make_controller(self.broker)

    def tearDown(self):
        self.broker.close()
        self.tmp.cleanup()

    def make_controller(self, broker):
        algorithm = HybridInvestmentAlgorithm(HybridConfig(training_window=30, quantum_enabled=False,
                                                            original_features_enabled=False))
        return AlgorithmPaperController(broker, self.instruments, algorithm)

    def observe_both(self, minute, *, size=1000, spread=0):
        fills = []
        for symbol in ("A", "B"):
            fills.extend(self.controller.observe(quote(symbol, minute, size=size, spread=spread)))
        return fills

    def fixed_targets(self, weights):
        self.controller.algorithm.propose = Mock(return_value={
            "assets": ["A", "B"], "proposed_weights": weights,
            "proposed_cash_weight": 1 - sum(weights), "risk_decision": {"allowed": True},
        })

    def test_real_hybrid_proposal_submits_and_fills_only_on_later_quotes(self):
        self.observe_both(0)
        result = self.controller.rebalance(history(), decision_id="hybrid-real")
        self.assertEqual(result["status"], "purchases_submitted")
        self.assertGreater(result["proposal"]["proposed_weights"][0], .9)
        self.assertEqual(self.broker.fills(), [])
        self.assertEqual(self.observe_both(0), [])
        fills = self.observe_both(1)
        self.assertTrue(fills)
        self.assertTrue(all(pd.Timestamp(fill["at"]) > BASE for fill in fills))
        self.assertGreaterEqual(self.broker.snapshot()["cash"], -1e-8)
        self.assertTrue(self.broker.ledger.verify()["valid"])

    def test_unknown_stale_future_or_misaligned_inputs_cannot_submit(self):
        self.controller.observe(quote("A", 0))
        with self.assertRaises(ValueError):
            self.controller.rebalance(history(), at=at(0))
        self.controller.observe(quote("B", 0))
        future = history().copy()
        future.index = future.index + pd.Timedelta(minutes=1)
        with self.assertRaises(ValueError):
            self.controller.rebalance(future, at=at(0))
        with self.assertRaises(ValueError):
            self.controller.rebalance(history(), at=at(2))
        with self.assertRaises(ValueError):
            self.controller.rebalance(history().rename(columns={"B": "UNKNOWN"}), at=at(0))
        self.assertEqual(self.broker.orders(), [])

    def test_multi_asset_cash_budget_reserves_fees_and_passes_observed_costs(self):
        self.broker.close()
        self.broker = make_algorithm_broker(self.path, account_id="fees", costs=CostModel(10, .2, 1))
        self.controller = self.make_controller(self.broker)
        self.fixed_targets([.5, .5])
        self.observe_both(0, spread=.02)
        result = self.controller.rebalance(history(), decision_id="fees")
        self.assertEqual(len(result["orders"]), 2)
        self.assertAlmostEqual(result["estimated_one_way_cost_bps"], 18.5)
        self.assertAlmostEqual(self.controller.algorithm.config.transaction_cost_bps, 18.5)
        np.testing.assert_array_equal(self.controller.algorithm.propose.call_args.kwargs["previous_weights"], [0, 0])
        fills = self.observe_both(1, spread=.02)
        self.assertEqual(len(fills), 2)
        self.assertAlmostEqual(sum(f["commission"] for f in fills), .4)
        self.assertGreaterEqual(self.broker.snapshot()["cash"], -1e-8)

    def test_sales_fill_before_purchases_use_the_proceeds(self):
        self.observe_both(-2)
        self.broker.submit(Order("seed", "A", "buy", 10, at(-2)), quote("A", -2))
        self.observe_both(-1)
        self.assertAlmostEqual(self.broker.snapshot()["cash"], 0)
        self.observe_both(0)
        self.fixed_targets([0, 1])
        sale = self.controller.rebalance(history(), decision_id="rotate-sell")
        self.assertEqual(sale["status"], "sales_submitted")
        self.assertTrue(sale["purchases_deferred_until_sales_fill"])
        new_orders = self.broker.orders()[1:]
        self.assertEqual([o["payload"]["side"] for o in new_orders], ["sell"])
        self.assertEqual(new_orders[0]["payload"]["quantity"], 10)
        np.testing.assert_array_equal(self.controller.algorithm.propose.call_args.kwargs["previous_weights"], [1, 0])
        self.assertEqual(self.controller.rebalance(history(), decision_id="too-early")["status"], "pending_orders")
        self.observe_both(1)
        self.assertAlmostEqual(self.broker.snapshot()["cash"], 100)
        buy = self.controller.rebalance(history(), decision_id="rotate-buy")
        self.assertEqual(buy["status"], "purchases_submitted")
        self.observe_both(2)
        self.assertEqual([p["symbol"] for p in self.broker.snapshot()["positions"]], ["B"])
        self.assertAlmostEqual(self.broker.snapshot()["cash"], 0)

    def test_restart_reuses_order_identity_and_old_controller_is_fenced(self):
        self.observe_both(0)
        self.fixed_targets([1, 0])
        self.controller.rebalance(history(), decision_id="durable")
        old = self.controller
        self.broker.close()
        self.broker = make_algorithm_broker(self.path, costs=CostModel(0, 0, 0))
        self.controller = self.make_controller(self.broker)
        self.observe_both(0)
        result = self.controller.rebalance(history(), decision_id="durable")
        self.assertEqual(result["status"], "already_processed")
        self.assertEqual(len(self.broker.orders()), 1)
        with self.assertRaises(RuntimeError):
            old.observe(quote("A", 1))

    def test_cancelled_batch_is_not_recreated_and_owner_stop_prevents_new_orders(self):
        self.observe_both(0)
        self.fixed_targets([1, 0])
        self.controller.rebalance(history(), decision_id="cancel")
        self.assertEqual(len(self.controller.cancel_pending()), 1)
        self.assertEqual(self.controller.rebalance(history(), decision_id="cancel")["status"], "already_processed")
        self.controller.rebalance(history(), decision_id="new")
        self.controller.stop("owner request")
        self.assertFalse(any(o["status"] in ("accepted", "partial") for o in self.broker.orders()))
        self.assertEqual(self.controller.rebalance(history(), decision_id="stopped")["status"], "owner_or_account_stopped")
        self.assertEqual(self.observe_both(1), [])

    def test_partial_liquidity_defers_another_rebalance(self):
        self.observe_both(0)
        self.fixed_targets([1, 0])
        self.controller.rebalance(history(), decision_id="partial")
        fills = self.observe_both(1, size=1)
        self.assertEqual(fills[0]["quantity"], 1)
        result = self.controller.rebalance(history(), decision_id="new-after-partial")
        self.assertEqual(result["status"], "pending_orders")
        self.assertEqual(len(self.broker.orders()), 1)


if __name__ == "__main__":
    unittest.main()
