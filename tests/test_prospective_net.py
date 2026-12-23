"""Temporary source and challenger ledgers, no network or active study access."""
from contextlib import closing
from decimal import Decimal as D
import importlib.util
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

from learning import netprob_study as v3
from scripts import prospective_net as subject


class Market:
    now = 500000.
    size = D("1")
    def book(self):
        return v3.Book(D(50000),D(50001),self.size,self.size,self.now,self.now,self.now)
    def packet(self):
        return dict(received=self.now,minimum_btc=".00006",minimum_usd=".5",lot_decimals=8,
                    compact=dict(returns_bps=[1]*12, spread_bps=1, range_bps=20,volume_ratio=1.4))


class Prospective(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name)/"source"
        self.work = Path(tmp.name)/"challenger"
        self.work.mkdir()
        self.market = Market()
        self.policy = subject.protocol(False)
        self.source_file = self.source/v3.ROOT/v3.FILE
        self.ledger_file = self.work/subject.FILE

    def clock(self):
        return self.market.now

    def source_step(self,interval=0):
        self.market.now += interval
        return v3.tick(self.source,self.market,lambda _:{"state":"abstained"},self.clock)

    def start(self):
        with closing(subject.open_ledger(self.work,self.clock()-10,self.policy)):
            pass
        self.source_step()
        digest = self.source_file.read_bytes()
        self.check()
        self.assertEqual(self.source_file.read_bytes(),digest)

    def check(self):
        subject.tick(self.source,self.work,self.policy,self.clock)
        return subject.summary(self.work)

    def test_pair_after_commit_common_prices_and_blocked_history(self):
        self.start()
        self.assertEqual(self.check()["states"],{"pending":1})
        self.source_step(6)
        self.assertEqual(self.check()["states"],{"pending":1})
        self.source_step(903)
        result = self.check()
        self.assertEqual(result["states"],{"paired":1})
        self.assertAlmostEqual(result["scores"]["conditional"]["brier"],1/144)
        self.assertEqual(result["scores"]["conditional"]["net_usd"],0)
        self.assertFalse(result["activation"])
        with closing(subject.reader(self.source_file)) as db:
            self.assertEqual(subject.training(db,int(self.clock()//86400)*86400),[])
            self.assertEqual(len(subject.training(db,self.clock()+1)),1)

    def test_committed_too_late_does_not_count(self):
        self.start()
        with closing(sqlite3.connect(self.ledger_file)) as db,db:
            commit = db.execute("select commitment from candidates").fetchone()[0]
            late = self.clock()+7
            db.execute("update witnesses set durable=?,witness=?",(late,v3.digest([commit,late])))
        self.source_step(6)
        self.assertEqual(self.check()["states"],{"late":1})
        self.source_step(909)
        self.assertEqual(self.check()["scores"],{})

    def test_no_retroactive_registration(self):
        self.source_step()
        self.market.now += 2
        self.assertEqual(self.check()["states"],{})
        self.source_step(2)
        self.source_step(902)
        self.assertEqual(self.check()["states"],{})

    def test_fail_closed_missing_witness_and_incompatible_protocol(self):
        self.start()
        with closing(sqlite3.connect(self.ledger_file)) as db,db:
            db.execute("delete from witnesses")
        self.source_step(2)
        self.assertEqual(self.check()["states"],{"invalid":1})
        self.policy["mode"]="other"
        with self.assertRaisesRegex(ValueError,"protocol_changed"):
            self.check()

    def test_unpriced_never_scored(self):
        self.start()
        self.source_step(46)
        self.assertEqual(self.check()["states"],{"unpriced":1})
        self.assertEqual(self.check()["scores"],{})

    def test_ledger_mutation_invalidates_summary(self):
        self.start()
        self.source_step(6)
        self.source_step(904)
        self.check()
        with closing(sqlite3.connect(self.ledger_file)) as db,db:
            db.execute("update outcomes set body='{}'")
        with self.assertRaisesRegex(ValueError,"result_changed"):
            subject.summary(self.work)

    @skipUnless(importlib.util.find_spec("river"),"isolated study-ml dependency")
    def test_full_rolling_model(self):
        q = self.market.packet()
        data = [(str(i),subject.features(q),int(i%7==0)) for i in range(30)]
        result = subject.candidates(q,data,True)
        self.assertEqual(set(result["p"]),{"river_adwin","incremental_logit","conditional"})
        self.assertTrue(all(0 <= v <= 1 for v in result["p"].values()))
        self.assertEqual(result,subject.candidates(q,data,True))

