import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from agents.opportunity_routing import native_only, sealed
from learning.team_forward import report
from learning.team_postseal import claim
from tests import test_entry_calibration as fixtures


class PostSealEntry(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CalibratedEntries()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.path = self.fixture.path
        self.directory = self.path.parent
        (self.directory / "agent-advisory.sqlite3").touch()
        self.t = self.fixture.t + 10

    def record(self, vote="PASS"):
        def review(directory, signal, proposal, at, digest, **kw):
            ballot = native_only(signal,proposal,at,digest,"fixture")
            if vote == "WAIT":
                ballot.pop("digest")
                ballot.update(opinion=vote,impact="specialist_risk_veto",observed=1,
                              participants=[{"model":"fixture","roles":[13]}],native_only=False)
                return sealed(ballot)
            return ballot
        with patch("learning.team_forward.time.time",return_value=self.t+0.1), patch("learning.team_forward.review",side_effect=review):
            return self.fixture.record("AAA", self.t)

    def test_first_complete_postseal_pair_prices_both_arms_before_compute(self):
        key = self.record("WAIT")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIn(key, self.fixture.cal.pending(db,self.t+1))
        _, stale = self.fixture.sample("AAA",10,self.t)
        _, mixed = self.fixture.sample("AAA",10,self.t+2)
        mixed["audit_depth"]["fx_depth"] = stale["audit_depth"]["fx_depth"]
        from paper_trading.market_orders import converted
        from paper_trading.qpu_forward import depth
        meta = mixed["audit_depth"]
        book = converted(depth(meta["native_depth"]),depth(meta["fx_depth"]))
        with closing(sqlite3.connect(self.path)) as db, db:
            self.fixture.cal.observe(db,key,meta,book,self.t+2)
            self.assertIsNone(db.execute("SELECT marked FROM team_forward_books").fetchone()[0])
        self.fixture.mark("AAA",12,self.t+5)
        self.fixture.mark("AAA",16,self.t+8)
        self.fixture.mark("AAA",11,self.t+905)
        before = report(self.directory,self.t+903)["postseal"]
        self.assertEqual((before["priced"],before["pending"]), (0,1))
        measured = report(self.directory,self.t+906)
        self.assertGreater(measured["baseline_net_chf"], 0)
        matched = measured["postseal"]
        self.assertLess(matched["baseline_chf"],0)
        self.assertEqual((matched["entry_books"],matched["priced"],matched["changed_priced"]),(1,1,1))
        self.assertEqual(matched["committee_chf"],0)
        self.assertEqual(matched["incremental_chf"],-matched["baseline_chf"])
        self.assertIsNone(matched["after_compute_incremental_chf"])
        self.assertEqual(report(self.directory,self.t+906,since=self.t+1)["postseal"]["opportunities"],0)
        with closing(sqlite3.connect(self.path)) as db:
            marked, book = db.execute("SELECT marked,book FROM team_forward_books").fetchone()
            self.assertEqual(marked,self.t+5)
            self.assertGreater(json.loads(book)["first_received"],self.t+.1)

    def test_budget_retry_and_missing_quotes_are_counted_without_imputation(self):
        key = self.record()
        self.record()
        self.assertEqual(claim(self.path,self.t+1),key)
        self.assertIsNone(claim(self.path,self.t+2))
        self.assertEqual(claim(self.path,self.t+7),key)
        self.assertIsNone(claim(self.path,self.t+18))
        self.fixture.mark("AAA",10,self.t+62)
        self.fixture.mark("AAA",11,self.t+905)
        matched = report(self.directory,self.t+906)["postseal"]
        self.assertEqual((matched["opportunities"],matched["missing_entry"],matched["priced"]),(1,1,0))
        self.assertIsNone(matched["incremental_chf"])

    def test_modified_receipt_is_excluded_and_native_agreement_has_zero_delta(self):
        self.record()
        self.fixture.mark("AAA",10,self.t+3)
        self.fixture.mark("AAA",11,self.t+905)
        matched = report(self.directory,self.t+906)["postseal"]
        self.assertEqual((matched["priced"],matched["changed_decisions"],matched["incremental_chf"]), (1,0,0))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE team_forward_books SET ballot=json_set(ballot,'$.opinion','WAIT')")
        invalid = report(self.directory,self.t+906)["postseal"]
        self.assertEqual((invalid["invalid_receipt"],invalid["priced"]),(1,0))
