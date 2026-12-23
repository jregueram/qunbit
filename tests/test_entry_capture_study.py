"""Synthetic books only. Production storage, network and wallets are not opened."""
from contextlib import closing
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
import tempfile
from unittest import TestCase

from learning import paired15 as pair, timed_probes
from scripts import entry_capture_study as study


class Capture(TestCase):
    def setUp(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        self.db = db
        db.row_factory = sqlite3.Row
        db.executescript(pair.SCHEMA)
        db.executescript(timed_probes.SCHEMA)
        db.execute("""CREATE TABLE operational_observations(
            cycle TEXT,market TEXT,at REAL,status TEXT,body TEXT,PRIMARY KEY(cycle,market))""")
        t = 30000
        def book(at):
            return dict(ask="1.01",bid="1.009",ask_size="25",bid_size="25",
                        ask_at=at-2,bid_at=at-1,received_at=at)
        obs = dict(at=t+4,market="gate:A_USDT",currency="USDT",base="A",bar=t,signal_cycle="100",
                   quote=book(t+3),step=".01",min_quantity="1",min_notional="3",
                   fee_fraction=.002,minimum_fee=".05",slippage=.0005,
                   closed_bars=[[t-i*300,1.-i*.001,t+2] for i in reversed(range(40))])
        timed_probes.observe(db,obs)
        kind="native_no_feasible_order"
        reason="entry_forecast_below_net_cost"
        proof=dict(kind="operational_result",cycle="100",market=obs["market"],currency="USDT",
                   bar=t,at=t+5,status=kind,reason=reason)
        db.execute("UPDATE timed_probes SET status=?,reason=?",(kind,reason))
        db.execute("INSERT INTO operational_observations VALUES(?,?,?,?,?)",
                   ("100",obs["market"],proof["at"],kind,json.dumps(proof)))
        self.last=t+904+pair.MAX_LAG
        self.mark=lambda:pair.mark(db,obs["market"],"USDT","A",book(t+909),
            {k:obs[k] for k in ("min_quantity","min_notional","step")},t+910,"scheduled_l2")

    def get(self,first=100):
        return study.capture(self.db,29900,self.last,first)[0]["USDT"]

    def test_unpriced_not_zero_and_censored_grace(self):
        self.assertIsNone(self.get()["declined"]["net_if_long"])
        self.mark()
        self.last-=1
        self.assertEqual(self.get()["declined"]["matured"],0)
        self.last+=1
        denied=self.get()["declined"]
        self.assertEqual((denied["matured"],denied["priced"],denied["high32"]["count"]),(1,1,1))
        self.assertLess(denied["net_if_long"],0)
        self.assertEqual(denied["models"]["cash"]["net"],0)
        self.assertIsNone(denied["models"]["classic_qpu"]["net"])

    def test_changed_blob_digest_rejected(self):
        self.mark()
        self.db.execute("UPDATE paired15 SET digest='bad'")
        with self.assertRaisesRegex(ValueError,"invalid_commitment"):
            self.get()

    def test_resealed_unsupported_source_and_altered_fee_rejected(self):
        self.mark()
        original=pair.unpack(*self.db.execute("SELECT outcome,digest FROM paired15").fetchone())
        for patch,reason in [({"source":"unsupported"},"exit_identity"),({"fee":"0"},"exit_replay"),
                             ({"parent":"bad"},"exit_identity")]:
            self.db.execute("UPDATE paired15 SET outcome=?,digest=?",pair.pack(dict(original,**patch)))
            with self.assertRaisesRegex(ValueError,reason):
                self.get()

    def test_resealed_changed_votes_or_cost_rejected(self):
        original=pair.unpack(*self.db.execute("SELECT entry,commitment FROM paired15").fetchone())
        for patch,reason in [({"minimum_fee":"0"},"unknown_economics"),({"votes":[False]*6},"recomputed_votes"),
                             ({"frozen_at":40000},"entry_identity")]:
            self.db.execute("UPDATE paired15 SET entry=?,commitment=?",pair.pack(dict(original,**patch)))
            with self.assertRaisesRegex(ValueError,reason):
                self.get()

    def test_mismatched_reason_and_epoch_rejected(self):
        with self.assertRaisesRegex(ValueError,"entry_identity"):
            self.get(101)
        self.db.execute("UPDATE timed_probes SET reason='other'")
        with self.assertRaisesRegex(ValueError,"status_mismatch"):
            self.get()

    def test_missing_observation_remains_unclassified(self):
        self.db.execute("DELETE FROM operational_observations")
        with self.assertRaisesRegex(ValueError,"missing_status_proof"):
            self.get()
        self.db.execute("UPDATE timed_probes SET status=NULL,reason=NULL")
        self.assertEqual(self.get()["by_reason"]["unclassified"]["matured"],1)
        self.assertEqual(self.get()["declined"]["matured"],0)

    def test_peak_requires_32_and_no_tie(self):
        self.assertIsNone(study.high32([2]*31))
        self.assertFalse(study.high32([2]*32))
        self.assertTrue(study.high32([2]*31+[3]))

    def test_wallet_settlement_recomputed_from_order_depth(self):
        r=dict(at=101,book={},epoch_sha256="test",depth_levels=[
            dict(quantity="1",price="10",observed=100,available="1",previous_spent="0")],
            fill=dict(currency="USD",side="buy",quantity="1",price="10.005",gross="10.01",fee=".05"),
            cost_usd="10.06")
        intent=dict(r,rules=dict(min_quantity="1",lot_step="1",min_notional="1"),
                    policy=dict(increment=".01",minimum=".05",fraction=".001",slippage=".0005"))
        self.assertEqual(study.settlement(r,intent),D("-10.06"))
        r["fill"]["gross"]="10.02"
        with self.assertRaisesRegex(ValueError,"order_cost"):
            study.settlement(r,intent)

    def test_reader_readonly_and_range_bound(self):
        with tempfile.TemporaryDirectory() as work:
            with closing(sqlite3.connect(Path(work)/"fixture")) as db:
                db.execute("CREATE TABLE a (x INT)")
            with closing(study.read(work,"fixture")) as db:
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("INSERT INTO a VALUES(1)")
            with self.assertRaisesRegex(ValueError,"invalid_range"):
                study.report(work,30000,25)

