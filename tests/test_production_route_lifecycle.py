import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from concurrent.futures import Future

from paper_trading.hybrid_allocation import propose
from paper_trading import hybrid_allocation
from paper_trading.model_arbiter import ForwardLedger, COSTS


class ProductionRouteLifecycle(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)/"study.db"
        self.now = 0
        self.symbol = "test"
        self.forecasts = dict(ridge=dict(predicted_return=.02,latency_ms=1.),
                              hybrid=dict(predicted_return=.02,latency_ms=1.))
        self.ledger = ForwardLedger(self.path,lambda:self.now)

    def trial(self, returns, *, count=12, expires=3000):
        first=self.now+2
        blocks = [[first+20*i,first+20*i+10] for i in range(12)]
        key=self.ledger.register(symbol=self.symbol,blocks=blocks,period_seconds=10,expires_at=expires)
        for start,end in blocks[:count]:
            self.now=start+1
            self.ledger.freeze(key,start,start,self.forecasts)
            self.now=end
            candidates={m:dict(dict.fromkeys(COSTS,0.),gross_return=value,fill_ratio=1.)
                        for m,value in zip(("ridge","hybrid"),returns)}
            self.ledger.settle(key,start,.02,candidates)
        return key

    def test_production_promotes_then_reverts_to_previous_validated_route_on_mature_outcomes(self):
        first=self.trial((.002,.01))
        self.assertEqual(self.ledger.decision(self.symbol,self.now)["winner"],"hybrid")
        second=self.trial((.01,.002))
        switched=self.ledger.decision(self.symbol,self.now)
        self.assertEqual(switched["winner"],"ridge")
        old_version=switched["model_lifecycle"]["previous_version"]
        last=self.trial((-.01,.005),count=8)
        previous=self.ledger.decision(self.symbol,self.now-1)
        self.assertEqual(previous["winner"],"ridge")
        restored=ForwardLedger(self.path).decision(self.symbol,self.now)
        self.assertEqual(restored["winner"],"hybrid")
        info=restored["model_lifecycle"]
        self.assertEqual(info["action"],"rollback_restored")
        self.assertEqual(info["restored_from"],old_version)
        self.assertEqual(info["windows"],8)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM model_routes").fetchone()[0],3)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outcomes WHERE trial=?",(last,)).fetchone()[0],8)

    def test_no_previous_qualified_method_withholds_new_proposal_after_restart(self):
        self.trial((.01,.002))
        self.trial((-.01,.005),count=8)
        job=Future()
        job.set_result(dict(forecast={"combined_return_prediction":1.,"classical_prediction":1.},
                            variance=.001,risk_aversion=5))
        with patch.object(hybrid_allocation,"_jobs",{}),patch.object(hybrid_allocation._pool,"submit",return_value=job):
            result=propose(symbol=self.symbol,closes=[(self.now-10*i,10.) for i in reversed(range(52))],
                           as_of=self.now,position_fraction=.7,cash_fraction=.3,spread_fraction=.001,
                           fee_fraction=.001,committee={},side="buy",arbiter_path=self.path)
        self.assertEqual(result["selection_basis"],"rollback_withheld")
        self.assertIsNone(result["target_fraction"])
        self.assertTrue(result["model_arbiter"]["withhold"])


    def test_error_learning_is_durable_and_frozen_prospectively_per_instrument(self):
        first = self.trial((.01,.002))
        with closing(sqlite3.connect(self.path)) as db:
            stats = db.execute("SELECT samples,last_label,residual_mean FROM forecast_learning").fetchall()
            self.assertEqual(len(stats),2)
            for count, last, residual in stats:
                self.assertEqual(count,12)
                self.assertEqual(last,self.now)
                self.assertAlmostEqual(residual,0)
        # Re-register with a deliberately biased prior to ensure the estimate
        # is learned numerically and the serving route remains fixed.
        with tempfile.TemporaryDirectory() as isolated:
            self.path=Path(isolated)/"different.db"
            self.now=0
            self.ledger=ForwardLedger(self.path,lambda:self.now)
            self.forecasts["hybrid"]["predicted_return"]=-.08
            self.trial((.01,.002))
            before=self.now
            self.ledger=ForwardLedger(self.path,lambda:self.now)
            key=self.trial((.01,.002),count=1)
            with closing(sqlite3.connect(self.path)) as db:
                import json
                settings=json.loads(db.execute("SELECT payload FROM trials WHERE id=?",(key,)).fetchone()[0])["calibration"]
                self.assertNotIn("ridge",settings)
                self.assertEqual(settings["hybrid"]["samples"],12)
                self.assertEqual(settings["hybrid"]["last_label"],before)
                self.assertAlmostEqual(settings["hybrid"]["offset"],.06)
