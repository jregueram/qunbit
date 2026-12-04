import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np
import pandas as pd

from qunbit_extension.original_bridge import OriginalQunbitBridge, extract_original, original_manifest
from qunbit_extension.integration import propose_for_existing_qunbit


class OriginalBridgeTests(unittest.TestCase):
    def setUp(self):
        self.bridge = OriginalQunbitBridge()

    def test_every_original_file_matches_user_archive(self):
        manifest = original_manifest(full=True)
        self.assertEqual(manifest["files_preserved"], 607)
        self.assertEqual(manifest["parse_errors"], [])
        self.assertEqual(manifest["archive_sha256"], "8db48fcd1f3fd4d622c4154d9a65ef2da66c233f49a81dd03f41f276f0c97e16")
        with tempfile.TemporaryDirectory() as d:
            destination = Path(d) / "preserved"
            root = extract_original(destination)
            for item in manifest["files"]:
                self.assertEqual(hashlib.sha256((root / item["path"]).read_bytes()).hexdigest(), item["sha256"])
            with self.assertRaises(ValueError):
                extract_original(destination)

    def test_original_momentum_and_weekly_trend(self):
        self.assertEqual(self.bridge.call("momentum", {"prices": [1, 2, 3]})["result"]["signal"], "buy")
        report = self.bridge.call("weekly_trend", {"closes": np.linspace(100, 130, 181).tolist(), "current_fraction": 0})
        self.assertLessEqual(report["result"]["target"], 0.10)
        self.assertTrue(report["result"]["rebalance"])

    def test_original_quantum_distribution_normalized(self):
        result = self.bridge.call("qaoa_probabilities", {"energies": [0, 1, 2, 3], "n": 2, "gamma": .3, "beta": .4})
        self.assertAlmostEqual(sum(result["result"]["probabilities"]), 1)
        self.assertFalse(result["source_modified"])
        from qunbit_extension.quantum import qaoa_distribution
        np.testing.assert_allclose(result["result"]["probabilities"], qaoa_distribution([0, 1, 2, 3], 2, .3, .4), atol=1e-12)

    def test_original_tournament_and_diversified_problem(self):
        report = self.bridge.call("qaoa_tournament", {})["result"]
        self.assertFalse(report["execution_authority"])
        histories = {asset: np.linspace(100, 120 + i, 40).tolist() for i, asset in enumerate(("BTC", "ETH", "PAXG"))}
        report = self.bridge.call("diversified_allocation", {"history": histories, "current_weights": [0, 0, 0]})["result"]
        self.assertEqual(len(report["energies"]), 8)
        self.assertEqual(report["assets"], ["BTC", "ETH", "PAXG"])

    def test_original_causal_quantum_allocation_and_expiry(self):
        start = 1704067200
        bars = [[start + (i + 1) * 300, 100 + i, start + (i + 1) * 300 + 1] for i in range(32)]
        now = pd.Timestamp(bars[-1][0] + 2, unit="s", tz="UTC").isoformat()
        result = self.bridge.call("quantum_allocation", {"bars": {"BTC": bars}, "asof": now, "source": "synthetic_test_only"})["result"]
        allocation = result["allocation"]
        self.assertEqual(allocation["qubits"], 3)
        self.assertEqual(allocation["backend"], "statevector_cpu")
        self.assertLessEqual(allocation["assets"]["BTC"]["max_buy_target_pct"], 12)

    def test_original_loss_and_session_guards(self):
        self.assertEqual(self.bridge.call("risk_loss_limit", {"equity": 9000, "peak": 10000, "day_open": 9000})["result"]["veto"], "drawdown_limit")
        session = {"day": "2024-01-01", "opening_equity": 10000, "opening_capital": 10000, "high": 10000, "stopped_at": None, "capital": 10000}
        result = self.bridge.call("portfolio_session_gate", {"session": session, "equity": 9800, "projected": 9800, "cash_after": 7000, "side": "buy", "at": 1704067200})["result"]
        self.assertEqual(result["veto"], "session_loss_stop")
        self.assertFalse(result["state_persisted"])
        good = self.bridge.call("portfolio_session_gate", {"session": session, "equity": 10000, "projected": 10000, "cash_after": 5900, "side": "buy", "at": 1704067200})["result"]
        self.assertEqual(good["veto"], "portfolio_exposure_limit")

    def test_original_order_veto_uses_cent_units(self):
        payload = {"book": {"bid": "100", "ask": "100.1", "bid_size": "10", "ask_size": "10", "bid_at": 100, "ask_at": 100},
                   "now": 100, "side": "buy", "quantity": 1, "held": 0, "gross": 1000, "fee": 1,
                   "cash": 10000, "equity": 10000, "projected": 9999, "peak": 10000, "day_open": 10000, "exposure": 1000, "halted": False}
        self.assertIsNone(self.bridge.call("risk_veto", payload)["result"]["veto"])
        payload["gross"] = 1600
        self.assertEqual(self.bridge.call("risk_veto", payload)["result"]["veto"], "order_size_limit")

    def test_arbitrary_original_actions_not_exposed(self):
        with self.assertRaises(ValueError):
            self.bridge.call("submit_physical_qpu_job", {})

    def test_original_features_are_prefix_causal_without_caps(self):
        prices = np.linspace(100, 130, 200).tolist()
        full = self.bridge.call("strategy_features", {"prices": {"A": prices}})["result"]
        prefix = self.bridge.call("strategy_features", {"prices": {"A": prices[:185]}})["result"]
        for name, values in prefix["features"]["A"].items():
            self.assertEqual(values, full["features"]["A"][name][:185])
        self.assertFalse(full["exposure_caps_applied"])

    def test_combined_algorithm_keeps_original_session_veto(self):
        rng = np.random.default_rng(8)
        prices = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, .01, (150, 4)), axis=0)),
                              index=pd.date_range("2024-01-01", periods=150, tz="UTC"), columns=list("ABCD"))
        account = {"equity_cents": 10000, "cash_cents": 10000, "peak_cents": 10000, "day_open_cents": 10000,
                   "as_of": prices.index[-1].isoformat(), "data_age_seconds": 0, "halted": False,
                   "session": {"day": prices.index[-1].date().isoformat(), "opening_equity": 10000, "opening_capital": 10000, "high": 10000, "stopped_at": None, "capital": 10000}}
        result = propose_for_existing_qunbit(prices, account=account, quantum_enabled=False, allocation_control="legacy_reference")
        self.assertGreaterEqual(result["proposed_cash_weight"], 0.60 - 1e-10)
        self.assertTrue(result["proposal_eligible_for_original_order_gates"])
        self.assertFalse(result["execution_authorized"])
        account["session"]["stopped_at"] = 1.0
        vetoed = propose_for_existing_qunbit(prices, account=account, quantum_enabled=False, allocation_control="legacy_reference")
        self.assertFalse(vetoed["proposal_eligible_for_original_order_gates"])


if __name__ == "__main__":
    unittest.main()
