import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from engines.quantum import belenos_decision as decision
from engines.quantum import belenos_live
from paper_trading.v2_market import Book, stamp
from paper_trading.v2_opportunities import scan


class BelenosDecisionTest(unittest.TestCase):
    def test_receipt_requires_same_instrument_side_inputs_provider_and_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            op = {
                "assets": {
                    "BTC": {
                        "energies": [0, 1, 2, 3],
                        "probabilities": [1, 0, 0, 0],
                        "beta": 1.0,
                        "gamma": 1.0,
                        "last_close_utc": stamp(1200),
                        "proposal_hash": "bar",
                    }
                },
                "targets_pct": [0, 4, 8, 12],
                "model_version": 1,
            }
            proposal = decision.opportunity(op, "BTC", "buy", "bar", 1220)
            decision.offer(directory, proposal, "BTC", "buy", 1220, False)
            key, expires, _ = proposal
            job = str(uuid4())
            with closing(belenos_live.connect(directory)) as db, db:
                db.execute(
                    "INSERT INTO submissions VALUES(?,?,?,?,?)",
                    (key, 1221, "completed", job, None),
                )
                db.execute(
                    "INSERT INTO results VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        key,
                        "BTC",
                        "buy",
                        expires,
                        1230,
                        job,
                        "qpu:belenos",
                        '{"00":509}',
                        '{"provider_shots":512}',
                    ),
                )

            def read(side="buy", at=1231):
                return decision.applicable(directory, proposal, "BTC", side, at)

            self.assertEqual(read()["target_pct"], 0)
            self.assertEqual(read()["detections"], 509)
            self.assertIsNone(read("sell"))
            self.assertIsNone(read(at=1229))
            self.assertIsNone(read(at=expires))
            self.assertIsNone(decision.opportunity(op, "BTC", "buy", "new bar", 1231))
            self.assertIsNone(
                decision.applicable(directory, proposal, "ETH", "buy", 1231)
            )
            with closing(belenos_live.connect(directory)) as db, db:
                db.execute(
                    "UPDATE results SET counts=?", (json.dumps({"00": 256, "01": 256}),)
                )
            self.assertIsNone(read())
            with closing(belenos_live.connect(directory)) as db, db:
                db.execute(
                    "UPDATE results SET counts=?,backend='sim:belenos'",
                    (json.dumps({"00": 512}),),
                )
            self.assertIsNone(read())

    def test_belenos_limits_both_sides_without_overriding_other_controls(self):
        book = Book(
            Decimal(100), Decimal("100.01"), Decimal(1000), Decimal(1000), 100, 100, 100
        )
        args = {
            "now": 100,
            "cash_chf": 9999,
            "equity_chf": 10000,
            "held_units": 0,
            "can_buy": True,
        }
        rising = list(range(50, 82))
        falling = list(range(160, 128, -1))

        def pick(side, history, **options):
            return scan(
                "venue:market", history, book, **{**args, "signal": side, **options}
            )["selected"]

        before = pick("buy", rising)
        after = pick("buy", rising, belenos_target_pct=4)
        self.assertGreater(Decimal(before["quantity"]), Decimal(after["quantity"]))
        self.assertIsNone(pick("buy", rising, belenos_target_pct=0))
        self.assertIsNone(
            pick("buy", rising, belenos_target_pct=12, committee_veto=True)
        )
        self.assertIsNone(
            pick("buy", rising, belenos_target_pct=12, physical_target_pct=0)
        )
        self.assertIsNone(pick("buy", rising, belenos_target_pct=12, can_buy=False))
        self.assertIsNotNone(pick("sell", falling, held_units=5))
        self.assertIsNone(pick("sell", falling, held_units=5, belenos_target_pct=12))
        self.assertIsNone(pick("sell", falling, held_units=0, belenos_target_pct=0))

    def test_preserve_first_verified_effect(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute(decision.SCHEMA)
            reading = {
                "job_id": "case",
                "instrument": "BTC",
                "side": "buy",
                "input_hash": "original",
                "received": 100,
                "expires": 200,
            }
            decision.record(db, reading, 99, "1", "0")
            decision.record(db, reading, 200, "1", "0")
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM belenos_decisions").fetchone()[0], 0
            )
            decision.record(db, reading, 110, "1", "1")
            decision.record(db, reading, 111, "1", "0")
            decision.record(db, reading, 112, "0", "0")
            self.assertEqual(
                db.execute(
                    "SELECT evaluated,outcome FROM belenos_decisions"
                ).fetchone(),
                (111, "veto_belenos"),
            )
