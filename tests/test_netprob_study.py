"""Forward-only study tests. Never read a user account, deployment state or market."""
from contextlib import closing
from decimal import Decimal as D
import sqlite3
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from learning import netprob_study as s


class Feed:
    def __init__(self):
        self.at = 100000.
        self.price = D('50000')
        self.lag = 0.
        self.size = D(1)
        self.calls = 0

    def book(self):
        self.calls += 1
        return s.Book(self.price-1,self.price+1,self.size,self.size,
                      self.at-self.lag,self.at-self.lag,self.at)

    def packet(self):
        return dict(received=self.at,minimum_btc="0.00006",minimum_usd="0.5",lot_decimals=8,
                    compact=dict(returns_bps=[1]*12,spread_bps=1,range_bps=20))


class Study(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.feed = Feed()
        self.path = self.root/s.ROOT/s.FILE

    def report(self):
        with patch.object(s.time,"time",return_value=self.feed.at):
            return s.report(self.root)

    def step(self, dt=0, llm=lambda x: {"state":"other_resident"}):
        self.feed.at += dt
        s.tick(self.root,self.feed,llm,lambda:self.feed.at)
        return self.report()["latest"]

    def priced(self, llm=lambda x: {"state":"other_resident"}):
        self.assertEqual(self.step(llm=llm)["state"],"sealed")
        self.assertEqual(self.step(2)["state"],"awaiting_exit")
        self.assertEqual(self.step(899)["state"],"awaiting_exit")
        self.assertEqual(self.feed.calls,1)
        return self.step(2)

    def test_busy_cannot_block_controls_or_ledger_and_prices_include_costs(self):
        def busy(_): raise TimeoutError("busy")
        row = self.priced(llm=busy)
        self.assertEqual((row["state"],row["model_state"]),("priced","busy_or_timeout"))
        report = self.report()
        self.assertEqual(report["samples"],1)
        self.assertEqual(report["next_slot"],101800)
        self.assertEqual(report["metrics"]["cash"]["net_probes_usd"],0)
        self.assertLess(report["metrics"]["always_long"]["net_probes_usd"],-.4)
        self.assertAlmostEqual(report["metrics"]["empirical"]["brier"],1/144)
        self.assertFalse(report["activation_allowed"])
        self.assertFalse((self.root/"paper_v2.sqlite3").exists())
        self.assertFalse((self.root/"llm-forward-btcchf-v1").exists())

    def test_restarts_use_same_slot_and_matured_labels_only(self):
        row = self.priced()
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            self.assertEqual(s.history(db,row["observed"]),[])
            self.assertEqual(len(s.history(db,row["observed"]+.1)),1)
        self.step(1800-903)
        self.assertEqual(self.report()["samples"],2)
        with closing(sqlite3.connect(self.path)) as db:
            p = db.execute("select predictions from samples order by slot desc limit 1").fetchone()[0]
            predictions = s.json.loads(p)
            self.assertEqual(predictions["mature_rows"],1)
            self.assertAlmostEqual(predictions["p"]["online"],1/13)

    def test_valid_model_only_scored_on_common_outcomes(self):
        self.priced(lambda _:dict(state="valid",model="qwen3.5:4b",p=.8))
        self.step(1800-903)
        self.step(2)
        self.step(902)
        report = self.report()
        b = report["metrics"]
        self.assertEqual(b["empirical"]["n"],2)
        self.assertEqual(b["qwen3.5:4b"]["n"],1)
        self.assertAlmostEqual(b["qwen3.5:4b"]["brier"],.64)
        self.assertLess(b["qwen3.5:4b"]["net_probes_usd"],0)
        self.assertAlmostEqual(b["qwen3.5:4b"]["paired_empirical_brier"],1/144)

    def test_predecision_quotes_rejected_even_if_received_now(self):
        self.step()
        self.feed.lag=4
        self.assertEqual(self.step(2)["detail"],"stale_or_predecision")
        self.feed.lag=0
        self.assertEqual(self.step(1)["state"],"awaiting_exit")
        self.feed.lag=2
        self.assertEqual(self.step(901)["detail"],"stale_or_predecision")
        self.assertEqual(self.step(150)["state"],"awaiting_exit_unpriced")
        self.assertEqual(self.report()["metrics"],{})

    def test_missed_cadence_never_backfills(self):
        self.step()
        self.step(149)
        self.assertEqual(self.step(1800)["state"],"sealed")
        self.assertEqual(self.step(1810)["state"],"sealed_unpriced")
        self.assertEqual(self.report()["samples"],2)
        self.assertEqual(self.report()["missed_slots"],1)

    def test_paused(self):
        self.step()
        (self.root/s.ROOT/"paused").touch()
        self.assertEqual(self.step(5)["state"],"sealed")
        self.assertEqual(self.report()["status"],"paused")
        self.assertEqual(self.feed.calls,0)

    def test_entry_depth_required(self):
        self.step()
        self.feed.size = D("0.00001")
        self.assertEqual(self.step(2)["detail"],"depth_or_minimum")
        self.assertEqual(self.step(44)["state"],"sealed_unpriced")
        self.assertEqual(self.report()["priced"],0)

    def test_changed_receipt_is_not_training_data(self):
        self.priced()
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("update samples set net_cents=100")
        self.assertEqual(self.report()["status"],"unverified")
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            with self.assertRaisesRegex(ValueError, "changed_net"):
                s.history(db,self.feed.at+1)

    def test_tamper_during_wait_and_unregistered_code(self):
        self.step()
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("update samples set fingerprint='invalid'")
        self.assertEqual(self.step(4)["detail"],"seal_changed")
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("update protocol set code_hash='other'")
        self.assertEqual(self.report()["status"],"unverified")
        with self.assertRaisesRegex(ValueError,"protocol_changed"):
            self.step()

    def test_rejects_invalid_opinions(self):
        for raw in ('{}','{"probability":true}','{"probability":NaN}', '{"probability":1.1}',
                    '{"probability":0.5,"probability":0.6}', 'null'):
            with self.assertRaises(ValueError):
                s.parse(raw)
        self.assertIsNone(s.parse('{"probability":null}'))
        self.assertEqual(s.parse('{"probability":0.25}'),.25)

