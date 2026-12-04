from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from learning import external_challenger as learn
from paper_trading import forward_capture
from paper_trading.model_arbiter import ForwardLedger


class IncrementalLearningTests(unittest.TestCase):
    def setUp(self):
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path=Path(directory.name)/"study.sqlite"

    def sample(self):
        return dict(source="authorized",group_id="trade-1",sample_id="1",symbol="ABC",period_seconds=300,
                    available_at=300,matured_at=600,features={"prior_return":0.},label=.03)

    def test_duplicates_edits_future_features_and_restart(self):
        sample=self.sample()
        self.assertEqual(learn.ingest(self.path,sample,now=599)["status"],"rejected")
        self.assertEqual(learn.ingest(self.path,dict(sample,features_at=301),now=600)["status"],"rejected")
        learn.ingest(self.path,sample,now=600)
        self.assertEqual(learn.ingest(self.path,sample,now=601)["status"],"duplicate")
        with closing(learn._open(self.path)) as db:
            frozen=learn.snapshot(db,"ABC",300)
            self.assertIsNone(frozen["own"])
            self.assertAlmostEqual(learn.predict(frozen["mixed"],0.,0.)[0],.03)
        self.assertEqual(learn.ingest(self.path,dict(sample,label=.04),now=601)["status"],"rejected")
        with closing(learn._open(self.path)) as db:
            self.assertIsNone(learn.snapshot(db,"ABC",300)["mixed"])

    def test_forward_ablation_real_capture_and_quarantine(self):
        learn.ingest(self.path,self.sample(),now=601)
        def observe(t, price):
            points=[(t-i*300,10.) for i in reversed(range(52))]
            points[-1]=(t,price)
            forecast={m:dict(predicted_return=0.,latency_ms=1.) for m in ("ridge","hybrid")}
            quote=dict(bid=price-.001,ask=price+.001,bid_size=500.,ask_size=500.,
                       bid_at=t+1,ask_at=t+1,observed_at=t+1)
            event=dict(symbol="ABC",points=points,equity=100.,fee=.0001,digest="snapshot",source="fixture",
                       quote=quote,trained_through=t,forecasts=forecast,targets=dict(ridge=0.,hybrid=0.),
                       variance=.01,risk_aversion=2.)
            return forward_capture.observe(self.path,event,lambda:t+2)
        start=observe(99900,10.)
        for i in range(12):
            bar=start+i*86400
            observe(bar,10.)
            observe(bar+300,10.3)
            report=ForwardLedger(self.path).decision("ABC",bar+302)
            if i<11:
                self.assertFalse(report["external_learning"].get("winner"))
        self.assertEqual(report["external_learning"]["winner"],"mixed")
        self.assertEqual(report["external_learning"]["model"]["samples"],{"authorized":1})
        self.assertGreater(report["external_learning"]["metrics"]["mixed"]["stressed_return"],0.)
        with closing(learn._open(self.path)) as db:
            self.assertEqual(learn.snapshot(db,"ABC",300)["own"]["samples"],{"qunbit_paper":12})
        from concurrent.futures import Future
        from unittest.mock import patch
        from paper_trading import hybrid_allocation
        future=Future()
        future.set_result(dict(forecast={"combined_return_prediction":0.,"classical_prediction":0.},
                               variance=.01,risk_aversion=2.))
        with patch.object(hybrid_allocation,"_jobs",{}),patch.object(hybrid_allocation._pool,"submit",return_value=future):
            result=hybrid_allocation.propose(symbol="ABC",closes=[(bar-300*i,10.) for i in reversed(range(52))],
                    as_of=bar+302,position_fraction=0.,cash_fraction=1.,spread_fraction=.0002,fee_fraction=.0001,
                    committee={},side="buy",arbiter_path=self.path)
        self.assertEqual(result["method"],"incremental_mixed")
        self.assertTrue(result["learning_changed_target"])
        self.assertGreater(result["target_fraction"],result["target_before_learning"])
        self.assertEqual(learn.status(self.path,as_of=bar+302)["own_samples"],12)
        # Fork a backup before quarantine. On a disjoint schedule the promoted
        # model now loses on every next observed bar; exercise actual rollback.
        import sqlite3
        original_path=self.path
        self.path=self.path.with_name("deteriorated.sqlite")
        with closing(sqlite3.connect(original_path)) as db,closing(sqlite3.connect(self.path)) as clone:
            db.backup(clone)
        next_start=observe(bar+600,10.)
        for i in range(12):
            new_bar=next_start+i*86400
            observe(new_bar,10.)
            observe(new_bar+300,9.7)
        rollback=ForwardLedger(self.path).decision("ABC",new_bar+302)["external_learning"]
        self.assertIsNone(rollback["winner"])
        self.assertEqual(rollback["action"],"rollback_to_base")
        self.assertEqual(rollback["previous_version"],report["external_learning"]["trial"])
        self.path=original_path
        learn.quarantine(self.path,"authorized","protocol changed")
        with closing(learn._open(self.path)) as db:
            db.execute("UPDATE external_learning_quarantine SET at=?",(bar+303,))
            db.commit()
        self.assertIsNone(ForwardLedger(self.path).decision("ABC",bar+304)["external_learning"]["winner"])

    def test_overlap_prefers_own_in_both_arrival_orders_and_restores_backup(self):
        import sqlite3
        from concurrent.futures import ThreadPoolExecutor
        for first in ("own","external"):
            path=self.path.with_name(first)
            sample=self.sample()
            own=lambda db: learn.learn_own(db,{"instrument":"ABC","period_seconds":300},300,
                                            {"prior_return":0.},-.02,600)
            if first=="own":
                with closing(learn._open(path)) as db,db:
                    own(db)
            with ThreadPoolExecutor(max_workers=3) as pool:
                results=list(pool.map(lambda i:learn.ingest(path,sample,now=601),range(3)))
            self.assertEqual(sum(r["status"]=="trained" for r in results),1)
            if first=="external":
                with closing(learn._open(path)) as db,db:
                    own(db)
            other=dict(sample,source="other",group_id="misleading",sample_id="other")
            self.assertEqual(learn.ingest(path,other,now=602)["status"],"duplicate")
            with closing(learn._open(path)) as db,closing(sqlite3.connect(str(path)+".restore")) as backup:
                db.backup(backup)
                result=learn.snapshot(backup,"ABC",300)
                self.assertEqual(result["own"],result["mixed"])
                self.assertEqual(result["own"]["samples"],{"qunbit_paper":1})
                self.assertEqual(result["own"]["return"][0],-.02)
                self.assertIsNone(learn.snapshot(backup,"ABC",300,599)["mixed"])
