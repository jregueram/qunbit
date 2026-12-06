from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from learning import local_python_cycles as local


def event(market, at, pnl):
    return dict(instrument=market, opened_at=at, closed_at=at+1, net_pnl_chf=pnl)


class LocalCyclesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.closed = [event("gate:TEST",1,-1)]
        with closing(sqlite3.connect(self.root/"paper_v2.sqlite3")) as db,db:
            db.execute("CREATE TABLE funding(id,asset,value_cents,at)")
            db.execute("INSERT INTO funding VALUES('genesis','CHF',10000,'campaign')")
        self.ledger = patch.object(local,"ledger",return_value=("campaign",self.closed))
        self.ledger.start()
        self.addCleanup(self.ledger.stop)
        self.risk = patch.object(local,"independent_tests",return_value={"ok":True})
        self.tests = self.risk.start()
        self.addCleanup(self.risk.stop)

    def test_isolated_trial_repair_and_idempotence(self):
        first = local.cycle(self.root,11)
        self.assertEqual(first["status"],"testing")
        self.assertFalse(local.veto(self.root,"gate:TEST","buy",12))
        path=self.root/"local-python-cycles"/(first["digest"]+".py")
        path.write_text("raise Exception('never execute untrusted disk contents')")
        later=local.cycle(self.root,local.PERIOD+11)
        self.assertTrue(later["repaired_code"])
        self.assertEqual(path.read_bytes(),local.source("gate:TEST"))
        self.assertEqual(local.cycle(self.root,local.PERIOD+13)["status"],"already_checked")
        self.assertEqual(self.tests.call_count,2)

    def trial(self):
        local.cycle(self.root,11)
        for day in range(7):
            self.closed.extend([event("gate:TEST",20+day*local.DAY,-1),
                                event("gate:OTHER",25+day*local.DAY,1)])
        return local.cycle(self.root,local.DAY*7+11)

    def test_forward_gates_active_expiry_sells_and_campaign_reset(self):
        report=self.trial()
        now=local.DAY*7+11
        self.assertEqual(report["status"],"validated")
        self.assertTrue(local.veto(self.root,"gate:TEST","buy",now))
        self.assertFalse(local.veto(self.root,"gate:TEST","buy",now+local.DAY))
        self.assertFalse(local.veto(self.root,"gate:TEST","sell",now))
        self.assertFalse(local.veto(self.root,"gate:OTHER","buy",now))
        with closing(sqlite3.connect(self.root/"paper_v2.sqlite3")) as db,db:
            db.execute("UPDATE funding SET at='new campaign'")
        self.assertFalse(local.veto(self.root,"gate:TEST","buy",now))

    def test_independent_failure_refuses_promotion(self):
        self.tests.return_value={"ok":False}
        self.assertEqual(self.trial()["status"],"not_validated")

    def test_future_and_cross_fold_labels_excluded(self):
        self.closed.append(event("gate:FUTURE",100,-100))
        self.assertEqual(local.discover(self.closed,90),"gate:TEST")
        rows=[event("gate:TEST",local.DAY-.5,-100),event("gate:TEST",2*local.DAY,-1)]
        evidence=local.prospective(rows,0,local.DAY+1,lambda market,side:False)
        self.assertFalse(evidence["qualified"])
        self.assertEqual(evidence["blocked"],0)
        self.assertEqual(evidence["excluded_cross_fold"],1)

