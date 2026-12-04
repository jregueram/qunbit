from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from paper_trading import forward_capture
from paper_trading.model_arbiter import ForwardLedger


class ForwardCaptureTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)/"forward.sqlite"
        self.t = 100000

    def event(self, bar, price=10., *, forecast=True):
        self.t = bar+3
        points = [(bar-(51-i)*300,10.) for i in range(52)]
        points[-1] = (bar,price)
        event = dict(symbol="FIXTURE", points=points, equity=1000., fee=.001, digest="price_hash", source="fixture",
                     quote=dict(bid=price-.01,ask=price+.01,bid_size=70.,ask_size=30.,
                                bid_at=bar+2,ask_at=bar+2,observed_at=bar+3))
        if forecast:
            event.update(trained_through=bar,
                         forecasts={"ridge":dict(predicted_return=.1,latency_ms=1.),"hybrid":dict(predicted_return=-.1,latency_ms=1.)},
                         targets={"ridge":1., "hybrid":0.})
        return event

    def observe(self, event):
        return forward_capture.observe(self.path,event,lambda:self.t)

    def test_registration_freeze_restart_and_mature_label(self):
        initial=99900
        start = self.observe(self.event(initial))
        self.assertEqual(start,initial+300)
        self.assertIsNone(self.observe(self.event(start,forecast=False)))
        event = self.event(start)
        self.observe(event)
        self.observe(event)
        # New call creates a fresh ledger connection, with only persisted data.
        end=start+300
        self.observe(self.event(end,price=11.,forecast=False))
        self.observe(self.event(end,price=11.,forecast=False))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM trials").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM predictions").fetchone()[0],1)
            rows = db.execute("SELECT received,payload FROM outcomes").fetchall()
            self.assertEqual(len(rows),1)
            at, payload=rows[0]; result=json.loads(payload)
            self.assertGreaterEqual(at,end)
            self.assertAlmostEqual(result["market_return"],.1)
            trade=result["candidates"]["ridge"]
            self.assertAlmostEqual(trade["gross_return"],.03)
            self.assertAlmostEqual(trade["spread"],.0006)
            self.assertAlmostEqual(trade["commission"],30*(10.01+10.99)*.001/1000)
            self.assertLess(trade["fill_ratio"],1)
            self.assertEqual(result["candidates"]["hybrid"]["commission"],0)
            self.assertEqual(result["evidence"]["publication_at"],end)
        self.assertIsNone(ForwardLedger(self.path).decision("FIXTURE",self.t)["winner"])

    def test_discontinuous_input_old_book_future_labels_and_missing_exit_depth(self):
        initial=99900
        wrong=self.event(initial);wrong["points"][4]=(initial-8,20)
        self.observe(wrong)
        self.assertFalse(self.path.exists())
        start=self.observe(self.event(initial))
        stale=self.event(start);stale["quote"]["ask_at"]=start-10
        self.observe(stale)
        future=self.event(start);future["trained_through"]=start+1
        self.observe(future)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM predictions").fetchone()[0],0)
        self.observe(self.event(start))
        end=self.event(start+300);end["quote"]["bid_size"]=.01
        self.observe(end)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0],0)
