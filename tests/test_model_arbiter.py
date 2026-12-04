from concurrent.futures import Future
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from paper_trading import hybrid_allocation
from paper_trading.model_arbiter import COSTS, METHODS, ForwardLedger, compare, revision


class ModelArbiterTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.now = 0
        self.path = Path(folder.name) / "study.db"
        self.study = ForwardLedger(self.path, lambda: self.now)
        self.symbol = "fixture"
        self.blocks = [[2 + i*20, 12 + i*20] for i in range(12)]
        self.key = self.study.register(symbol=self.symbol, blocks=self.blocks, period_seconds=10, expires_at=300)
        self.forecasts = {m: {"predicted_return": pred, "latency_ms": 5}
                          for m, pred in (("ridge", .02), ("hybrid", -.02))}
        self.result = {m: {**dict.fromkeys(COSTS, 0.0001), "gross_return": gross, "fill_ratio": .9}
                       for m, gross in (("ridge", .01), ("hybrid", -.01))}

    def collect(self, records=None):
        for start,end in self.blocks:
            self.now = start+1
            self.study.freeze(self.key, start, start, self.forecasts)
            self.now = end
            self.study.settle(self.key, start, .021, records or self.result)

    def test_selects_paired_method_on_matured_evidence_and_expires(self):
        self.collect()
        decision = self.study.decision(self.symbol, self.now)
        self.assertEqual(decision["winner"], "ridge")
        self.assertEqual(decision["revision"], revision())
        stats = decision["metrics"]["ridge"]
        self.assertAlmostEqual(stats["net_return"], (1+.01-5*.0001)**12-1)
        self.assertEqual(stats["accuracy"], 1.)
        self.assertGreater(decision["comparisons"]["ridge"]["quality_votes"]["accuracy"], 0)
        self.assertLess(decision["comparisons"]["ridge"]["p_against_cash"], .05)
        for t, name in [(100, self.symbol), (301, self.symbol), (250, "different")]:
            self.assertIsNone(self.study.decision(name,t)["winner"])

    def test_costs_and_missing_windows_prevent_promotion(self):
        costly = {m: dict(row, compute_cost=.04) for m,row in self.result.items()}
        self.collect(costly)
        decision = self.study.decision(self.symbol, self.now)
        self.assertIsNone(decision["winner"])
        self.assertLess(decision["metrics"]["ridge"]["net_return"],0)

    def test_ledger_rejects_late_freeze_or_premature_settlement(self):
        start,end = self.blocks[0]
        self.now=end
        with self.assertRaises(ValueError):
            self.study.freeze(self.key,start,start,self.forecasts)
        self.now=start+1
        self.study.freeze(self.key,start,start,self.forecasts)
        with self.assertRaises(ValueError):
            self.study.settle(self.key,start,.021,self.result)
        self.assertIsNone(self.study.decision(self.symbol,250)["winner"])

    def test_ordinary_entry_point_uses_winning_field_only_after_validation(self):
        params = dict(symbol=self.symbol, closes=[(250 - 10*i, 1.) for i in reversed(range(52))], as_of=250,
                      position_fraction=.1, cash_fraction=.9, spread_fraction=.001,
                      fee_fraction=.001, committee={}, side="buy", arbiter_path=self.path)
        job = Future()
        job.set_result(dict(forecast={"combined_return_prediction":-.02,"classical_prediction":.02},
                            variance=.001,risk_aversion=5))
        with patch.object(hybrid_allocation, "_jobs", {}), patch.object(hybrid_allocation._pool,"submit", return_value=job):
            before=hybrid_allocation.propose(**params)
            self.assertEqual(before["selection_basis"], "paper_incumbent_unvalidated")
            self.assertEqual(before["target_fraction"], 0)
            self.collect()
            after=hybrid_allocation.propose(**params)
            self.assertEqual(after["method"],"ridge_cpu")
            self.assertEqual(after["selection_basis"],"paired_forward")
            self.assertEqual(after["target_fraction"],1.)
            mismatch = hybrid_allocation.propose(**dict(params, closes=[(i,1.) for i in range(52)]))
            self.assertEqual(mismatch["model_arbiter"]["status"], "abstain")
            self.assertIsNone(mismatch["model_arbiter"]["winner"])
