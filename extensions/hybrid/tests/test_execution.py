import json
from pathlib import Path
import tempfile
import unittest
import sqlite3

from qunbit_extension.contracts import CostModel, Instrument, Order, PaperRiskLimits, Quote
from qunbit_extension.execution import PaperBroker, execution_schedule, microcapital_check
from qunbit_extension.persistence import Ledger


def at(minute):
    return f"2024-01-01T10:{minute:02}:00+00:00"


def quote(minute, price=10, size=1000):
    return Quote("TEST", at(minute), price, price, size, size)


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "paper.sqlite"
        self.broker = PaperBroker(self.path, costs=CostModel(0, 0, 0))
        self.broker.register_instrument(Instrument("TEST", quantity_step=0.1, min_quantity=0.1))

    def tearDown(self):
        self.broker.close()
        self.tmp.cleanup()

    def buy(self, quantity=3, created=0, ident="entry"):
        return self.broker.submit(Order(ident, "TEST", "buy", quantity, at(created)), quote(created))

    def test_decision_cannot_fill_same_quote_and_cash_identity(self):
        self.buy()
        self.assertEqual(self.broker.on_quote(quote(0)), [])
        fill = self.broker.on_quote(quote(1, 11))[0]
        self.assertEqual(fill["price"], 11)
        self.assertAlmostEqual(self.broker.snapshot()["cash"], 67)
        self.broker.on_quote(quote(2, 12))
        self.assertAlmostEqual(self.broker.snapshot()["equity"], 103)
        self.broker.submit(Order("exit", "TEST", "sell", 3, at(2)), quote(2, 12))
        self.broker.on_quote(quote(3, 13))
        self.assertAlmostEqual(self.broker.snapshot()["cash"], 106)
        self.assertEqual(self.broker.snapshot()["positions"], [])
        self.assertTrue(self.broker.ledger.verify()["valid"])

    def test_order_idempotency_and_conflicting_reuse(self):
        self.buy()
        self.buy()
        self.assertEqual(len(self.broker.orders()), 1)
        with self.assertRaises(ValueError):
            self.buy(2)
        self.broker.on_quote(quote(1))
        self.broker.on_quote(quote(1))
        self.assertEqual(len(self.broker.fills()), 1)

    def test_partial_liquidity_and_restart(self):
        self.buy()
        self.assertEqual(self.broker.on_quote(quote(1, size=10))[0]["quantity"], 1)
        self.assertEqual(self.broker.orders()[0]["status"], "partial")
        self.broker.close()
        self.broker = PaperBroker(self.path, costs=CostModel(0, 0, 0))
        self.assertEqual(self.broker.on_quote(quote(2))[0]["quantity"], 2)
        self.assertEqual(self.broker.orders()[0]["status"], "filled")
        self.assertEqual(len(self.broker.fills()), 2)

    def test_split_brain_is_blocked(self):
        with self.assertRaises(RuntimeError):
            PaperBroker(self.path)

    def test_limit_has_no_unobserved_intrabar_fill(self):
        self.broker.submit(Order("limit", "TEST", "buy", 2, at(0), kind="limit", limit_price=9), quote(0))
        self.assertEqual(self.broker.on_quote(quote(1, 9.5)), [])
        self.assertEqual(self.broker.on_quote(quote(2, 8.5))[0]["price"], 8.5)

    def test_stop_gap_fills_observed_price_and_can_reduce_risk(self):
        self.buy()
        self.broker.on_quote(quote(1))
        self.broker.submit(Order("stop", "TEST", "sell", 3, at(1), kind="stop", stop_price=9), quote(1))
        fills = self.broker.on_quote(quote(2, 7))
        self.assertEqual(fills[0]["price"], 7)
        self.assertAlmostEqual(self.broker.snapshot()["equity"], 91)
        self.assertTrue(self.broker.snapshot()["stopped"])

    def test_stale_and_future_data_rejected(self):
        with self.assertRaises(ValueError):
            self.broker.submit(Order("stale", "TEST", "buy", 1, at(20)), quote(0))
        with self.assertRaises(ValueError):
            self.broker.submit(Order("future", "TEST", "buy", 1, at(0)), quote(1))

    def test_symbol_limit_and_short_limit(self):
        self.assertEqual(self.buy(6)["status"], "rejected")
        row = self.broker.submit(Order("short", "TEST", "sell", 1, at(0)), quote(0))
        self.assertEqual(row["status"], "rejected")

    def test_kill_cancels_without_liquidation(self):
        self.buy()
        self.broker.on_quote(quote(1))
        self.broker.stop()
        self.assertAlmostEqual(self.broker.snapshot()["positions"][0]["quantity"], 3)
        self.assertTrue(self.broker.snapshot()["stopped"])

    def test_reconciliation_failure_stops_entries(self):
        result = self.broker.reconcile({}, 99)
        self.assertFalse(result["matched"])
        self.assertTrue(self.broker.snapshot()["stopped"])

    def test_separate_paper_capitals_consume_same_market_event(self):
        self.buy(1)
        with PaperBroker(self.path, account_id="paper_10000", starting_cash=10000, costs=CostModel(0, 0, 0)) as other:
            other.submit(Order("other", "TEST", "buy", 100, at(0)), quote(0))
            self.broker.on_quote(quote(1))
            other.on_quote(quote(1))
            self.assertEqual(len(other.fills()), 1)
            self.assertAlmostEqual(other.snapshot()["equity"], 10000)
            self.assertAlmostEqual(self.broker.snapshot()["equity"], 100)

    def test_schedule_and_microcapital(self):
        self.assertAlmostEqual(execution_schedule(17, 3, [1, 2, 3]).sum(), 17)
        self.assertEqual(microcapital_check(100, 150, 1, 1)["decision"], "cash")


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger = Ledger(Path(self.tmp.name) / "audit.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def test_audit_tamper_and_restoration(self):
        self.ledger.append("decision", {"x": 1})
        backup = Path(self.tmp.name) / "backup.sqlite"
        receipt = self.ledger.backup(backup)
        self.assertTrue(receipt["valid"])
        with self.assertRaises(sqlite3.IntegrityError):
            with self.ledger.transaction() as con:
                con.execute("UPDATE events SET payload='{}' WHERE seq=1")
        # A database owner can remove a trigger. The hash chain must still detect
        # such corruption; SQL immutability is not a signature against the owner.
        with self.ledger.transaction() as con:
            con.execute("DROP TRIGGER events_no_update")
            con.execute("UPDATE events SET payload='{}' WHERE seq=1")
        self.assertFalse(self.ledger.verify()["valid"])
        self.assertTrue(Ledger(backup).verify(trusted_head=receipt["head"])["valid"])

    def test_point_in_time_memory_immutable_ids(self):
        self.ledger.remember("release", "macro", {"value": 3}, at(2))
        self.assertEqual(self.ledger.recall("macro", at(1)), [])
        self.assertEqual(len(self.ledger.recall("macro", at(2))), 1)
        with self.assertRaises(ValueError):
            self.ledger.remember("release", "macro", {"value": 4}, at(2))

    def test_fencing_old_writer_after_expiry(self):
        token = self.ledger.acquire_lease("a", "one", ttl=1, now=10)
        newer = self.ledger.acquire_lease("a", "two", ttl=1, now=12)
        self.assertGreater(newer, token)
        with self.ledger.transaction() as con:
            with self.assertRaises(RuntimeError):
                self.ledger.require_lease(con, "a", "one", token, now=12.1)

    def test_model_promotion_and_rollback(self):
        metrics = {"evaluation": "out_of_sample", "samples": 100, "net_score": 1, "max_drawdown": 0.1}
        self.ledger.register_model("v1", "test", {"weights": [1]}, metrics)
        self.ledger.promote_model("v1", 0, 0.2)
        self.ledger.register_model("v2", "test", {"weights": [2]}, {**metrics, "net_score": 2}, parent="v1")
        self.ledger.promote_model("v2", 0, 0.2)
        self.ledger.rollback_model("test", "v1")
        with self.ledger.transaction() as con:
            current = con.execute("SELECT id FROM models WHERE state='champion'").fetchone()[0]
        self.assertEqual(current, "v1")
        self.ledger.register_model("bad", "test", {}, {**metrics, "evaluation": "training"})
        with self.assertRaises(ValueError):
            self.ledger.promote_model("bad", 0, 0.2)


if __name__ == "__main__":
    unittest.main()
