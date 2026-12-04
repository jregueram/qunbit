import json
from pathlib import Path
import tempfile
import unittest

import numpy as np
import pandas as pd

from qunbit_extension.data import synthetic_ohlcv
from qunbit_extension.integration import QunbitExtension, LegacyRegistry
from qunbit_extension.hybrid import HybridInvestmentAlgorithm, HybridConfig


class IntegrationTests(unittest.TestCase):
    def test_analysis_is_prefix_causal_and_has_no_execution_permission(self):
        frame = synthetic_ohlcv(100)
        extension = QunbitExtension()
        cutoff = frame.index[70].isoformat()
        before = extension.analyze(frame, as_of=cutoff)
        frame.loc[frame.index[71]:, "close"] *= 10
        after = extension.analyze(frame, as_of=cutoff)
        self.assertEqual(before, after)
        self.assertFalse(before["execution_authorized"])
        json.dumps(before, allow_nan=False)

    def test_original_functions_must_be_explicit_and_versioned(self):
        registry = LegacyRegistry()
        with self.assertRaises(RuntimeError):
            registry.call("qunbit.original.example", {})
        registry.register("qunbit.original.example", lambda x: {"value": x["value"] + 1}, source_version="test_fixture_only", input_schema={"value": "number"}, output_schema={"value": "number"})
        self.assertEqual(registry.call("qunbit.original.example", {"value": 2}), {"value": 3})
        with self.assertRaises(ValueError):
            registry.register("qunbit.original.example", lambda x: x, source_version="v2", input_schema={"x": "x"}, output_schema={"x": "x"})

    def test_allocation_stays_in_research_namespace(self):
        x = np.random.default_rng(7).normal(0, .01, (80, 4))
        result = QunbitExtension().allocate(x, method="cvar")
        self.assertAlmostEqual(sum(result["weights"]), 1)
        self.assertEqual(result["evaluation"], "in_sample_description")
        self.assertFalse(result["profitability_proven"])

    def test_classical_hybrid_mature_labels_and_risk_veto(self):
        rng = np.random.default_rng(7)
        prices = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, .01, (160, 4)), axis=0)),
                              index=pd.date_range("2024-01-01", periods=160, tz="UTC"), columns=list("ABCD"))
        algo = HybridInvestmentAlgorithm(HybridConfig(quantum_enabled=False))
        result = algo.propose(prices, equity=100, peak_equity=100, day_start_equity=100)
        self.assertAlmostEqual(sum(result["proposed_weights"]) + result["proposed_cash_weight"], 1)
        for prediction in result["forecasts"].values():
            self.assertLess(prediction["last_training_feature_at"], result["as_of"])
            self.assertEqual(prediction["last_training_label_at"], result["as_of"])
        stopped = algo.propose(prices, equity=100, peak_equity=100, day_start_equity=100, manual_stop=True)
        self.assertFalse(stopped["risk_decision"]["allowed"])


class ApiTests(unittest.TestCase):
    def setUp(self):
        try:
            from fastapi.testclient import TestClient
            from qunbit_extension.api import create_app
        except ImportError:
            self.skipTest("Optional FastAPI dependencies absent")
        self.token = "private-test-token-at-least-24-characters"
        self.client = TestClient(create_app(self.token))
        self.headers = {"Authorization": f"Bearer {self.token}"}

    def test_authentication_and_no_live_route(self):
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertEqual(self.client.get("/v1/describe").status_code, 401)
        self.assertEqual(self.client.get("/v1/describe", headers=self.headers).status_code, 200)
        self.assertEqual(self.client.post("/live/order", headers=self.headers, json={}).status_code, 404)

    def test_schema_is_authenticated_and_requests_bounded(self):
        self.assertEqual(self.client.get("/v1/openapi.json").status_code, 401)
        schema = self.client.get("/v1/openapi.json", headers=self.headers)
        self.assertEqual(schema.status_code, 200)
        self.assertIn("/v1/analyze", schema.json()["paths"])
        response = self.client.post("/v1/allocate", headers=self.headers, json={"returns": [[1, 2]], "execute": True})
        self.assertEqual(response.status_code, 422)

    def test_api_allocation_and_analysis(self):
        data = np.random.default_rng(1).normal(0, .01, (20, 3)).tolist()
        response = self.client.post("/v1/allocate", headers=self.headers, json={"returns": data})
        self.assertEqual(response.status_code, 200, response.text)
        frame = synthetic_ohlcv(80).reset_index()
        frame["timestamp"] = frame.timestamp.astype(str)
        response = self.client.post("/v1/analyze", headers=self.headers, json={"rows": frame.to_dict("records")})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["execution_authorized"])

    def test_qunbit_default_route_has_no_legacy_exposure_or_session_veto(self):
        dates = pd.date_range("2024-01-01", periods=160, tz="UTC")
        prices = np.column_stack([100 * np.exp(np.arange(160) * .004),
                                  100 * np.exp(np.arange(160) * .002)])
        account = {"equity_cents": 1000000, "cash_cents": 1000000,
                   "peak_cents": 2000000, "day_open_cents": 2000000,
                   "as_of": dates[-1].isoformat(), "data_age_seconds": 0,
                   "halted": False, "session": {"stopped_at": 1}}
        request = {"timestamps": [t.isoformat() for t in dates], "symbols": ["A", "B"],
                   "prices": prices.tolist(), "account": account, "quantum_enabled": False}
        response = self.client.post("/v1/qunbit/propose", headers=self.headers, json=request)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["allocation_control"], "algorithm")
        self.assertGreater(sum(result["proposed_weights"]), .99)
        self.assertLess(result["proposed_cash_weight"], .01)
        self.assertTrue(result["proposal_eligible_for_algorithm_execution"])
        self.assertFalse(result["fixed_40_percent_exposure_applied"])
        self.assertFalse(result["fixed_session_drawdown_veto_applied"])
        self.assertFalse(result["execution_authorized"])
        account["fee_bps"] = 100
        expensive = self.client.post("/v1/qunbit/propose", headers=self.headers, json=request)
        self.assertEqual(expensive.status_code, 200, expensive.text)
        self.assertGreater(expensive.json()["proposed_cash_weight"], .999)
        self.assertEqual(expensive.json()["optimization_cost_bps"], 100)
        account["fee_bps"] = 0
        account["halted"] = True
        response = self.client.post("/v1/qunbit/propose", headers=self.headers, json=request)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["proposal_eligible_for_algorithm_execution"])

    def test_existing_positions_require_current_weights(self):
        from qunbit_extension.integration import propose_for_existing_qunbit
        dates = pd.date_range("2024-01-01", periods=160, tz="UTC")
        prices = pd.DataFrame(np.column_stack([100 * np.exp(np.arange(160) * .004),
                                               100 * np.exp(np.arange(160) * .002)]),
                              index=dates, columns=["A", "B"])
        account = {"equity_cents": 10000, "cash_cents": 5000,
                   "as_of": dates[-1].isoformat(), "data_age_seconds": 0, "halted": False}
        with self.assertRaisesRegex(ValueError, "current_weights required"):
            propose_for_existing_qunbit(prices, account=account, quantum_enabled=False)
        account["current_weights"] = {"A": .5, "B": 0}
        result = propose_for_existing_qunbit(prices, account=account, quantum_enabled=False)
        self.assertTrue(result["proposal_eligible_for_algorithm_execution"])
        account["current_weights"]["A"] = .7
        with self.assertRaisesRegex(ValueError, "same account valuation"):
            propose_for_existing_qunbit(prices, account=account, quantum_enabled=False)


if __name__ == "__main__":
    unittest.main()
