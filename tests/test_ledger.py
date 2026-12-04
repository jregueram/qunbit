import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from backend.ledger import IntegrityError, Ledger
from brokers.simulator.venue import Quote


class PaperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "account.sqlite"
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.book = Ledger(self.path, clock=lambda: self.now)

    def quote(self, *, offset=0, depth=20, bid=999, ask=1001):
        return Quote(bid, ask, self.now + timedelta(seconds=offset), depth)

    def test_roundtrip_reopens_with_exact_costs(self):
        first = self.book.demo("roundtrip.1")
        self.assertEqual((first["status"], first["price_chf"]), ("filled", 10.02))
        checkpoint = self.book.state()
        self.assertEqual(checkpoint["cash_chf"], 9489.93)
        self.assertEqual(checkpoint["equity_chf"], 9499.93)
        self.assertEqual(checkpoint, Ledger(self.path).state())
        second = self.book.demo("roundtrip.2")
        self.assertEqual(second["price_chf"], 9.88)
        self.assertEqual(second["realized_net_cents"], -24)
        state = self.book.state()
        self.assertEqual(state["positions"], [])
        self.assertEqual(state["realized_pnl_chf"], -0.24)
        self.assertEqual(state["realized_pnl_chf"], state["net_pnl_chf"])
        self.assertEqual(state["commission_chf"], 0.1)
        hold = self.book.demo("roundtrip.3")
        self.assertEqual((hold["status"], hold["fill"]), ("abstained", None))
        self.assertEqual(self.book.state()["equity_chf"], 9499.76)

    def test_writers_race_one_fill(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            receipts = list(pool.map(lambda _: self.book.demo("same-key"), range(24)))
        self.assertTrue(all(r == receipts[0] for r in receipts))
        state = self.book.state()
        self.assertEqual(
            (state["order_count"], state["positions"][0]["quantity"]), (1, 1)
        )
        with self.assertRaisesRegex(ValueError, "conflict"):
            self.book.submit("same-key", "sell", 1, self.quote())

    def test_export_not_limited_to_dashboard_window(self):
        for i in range(101):
            self.book.demo(str(i))
        exported = self.book.orders()
        self.assertEqual(len(self.book.state()["orders"]), 100)
        self.assertEqual(
            [o["request_id"] for o in exported], [str(i) for i in range(101)]
        )
        self.assertTrue(all(o["evidence"]["previous_audit_hash"] for o in exported))

    def test_client_reconciles_before_delayed_submission(self):
        cancelled = self.book.reconcile_demo("delayed")
        self.assertEqual((cancelled["status"], cancelled["fill"]), ("cancelled", None))
        recovered = Ledger(self.path, clock=lambda: self.now)
        self.assertEqual(recovered.demo("delayed"), cancelled)
        self.assertEqual(recovered.reconcile_demo("delayed"), cancelled)
        self.assertEqual(recovered.state()["order_count"], 1)
        self.assertEqual(recovered.state()["cash_chf"], 9500)
        self.assertEqual(recovered.demo("new")["side"], "buy")

    def test_client_reconciles_after_completed_submission(self):
        placed = self.book.demo("sent")
        before = self.book.state()
        self.assertEqual(self.book.reconcile_demo("sent"), placed)
        self.assertEqual(self.book.state(), before)
        self.book.submit("manual", "buy", 1, self.quote())
        with self.assertRaisesRegex(ValueError, "conflict"):
            self.book.reconcile_demo("manual")

    def test_submit_racing_reconnect_has_one_terminal_receipt(self):
        from threading import Barrier

        barrier = Barrier(2)

        def race(operation):
            barrier.wait(timeout=5)
            return operation("reconnect-race")

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(race, (self.book.demo, self.book.reconcile_demo)))
        self.assertEqual(results[0], results[1])
        self.assertIn(results[0]["status"], ("filled", "cancelled"))
        self.assertEqual(self.book.orders(), results[:1])

    def test_stale_future_illiquid_and_live(self):
        for offset in (-31, 1):
            receipt = self.book.submit(str(offset), "buy", 1, self.quote(offset=offset))
            self.assertEqual(receipt["reason"], "future_or_stale_quote")
        self.assertEqual(
            self.book.submit("empty", "buy", 1, self.quote(depth=0))["reason"],
            "no_liquidity",
        )
        with self.assertRaisesRegex(ValueError, "live_execution_disabled"):
            self.book.submit("live", "buy", 1, self.quote(), mode="live")
        self.assertEqual(self.book.state()["cash_chf"], 9500)

    def test_lost_ack_recovery(self):
        q = self.quote(depth=2)
        submit = lambda: self.book.submit(
            "delayed", "buy", 3, q, simulate_lost_ack=True
        )
        self.assertEqual(submit()["status"], "unknown")
        self.book = Ledger(self.path, clock=lambda: self.now)
        self.assertEqual(submit()["status"], "unknown")
        self.assertEqual(self.book.demo("blocked")["reason"], "reconciliation_required")
        with self.assertRaisesRegex(ValueError, "reconcile_before_cancel"):
            self.book.control("cancel_pending")
        self.book.control("broker_down")
        with self.assertRaisesRegex(ValueError, "broker_offline"):
            self.book.control("reconcile")
        self.book.control("broker_up")
        self.book.control("reconcile")
        self.assertEqual(submit()["status"], "partially_filled")
        self.assertEqual(self.book.control("reconcile")["positions"][0]["quantity"], 2)

    def test_halt_primary_failure_and_broker_down(self):
        self.book.demo("open")
        self.assertEqual(
            self.book.control("cancel_pending")["positions"][0]["quantity"], 1
        )
        self.book.control("halt")
        self.assertEqual(self.book.demo("halted")["reason"], "emergency_stop")
        self.book.control("primary_down")
        with self.assertRaisesRegex(ValueError, "reconcile_before_resume"):
            self.book.control("resume")
        self.assertTrue(self.book.control("reconcile")["halted"])
        self.book.control("resume")
        self.book.control("broker_down")
        self.assertEqual(self.book.demo("offline")["reason"], "broker_offline")
        self.book.control("broker_up")
        self.assertEqual(
            self.book.demo("reconnected")["reason"], "reconciliation_required"
        )
        self.book.control("reconcile")
        self.assertEqual(
            self.book.submit("close", "sell", 1, self.quote())["status"], "filled"
        )

    def test_risk_limits_and_loss(self):
        self.assertEqual(
            self.book.submit("short", "sell", 1, self.quote())["reason"],
            "shorting_disabled",
        )
        self.assertEqual(
            self.book.submit("large", "buy", 200, self.quote())["reason"],
            "order_size_limit",
        )
        self.book.submit("long", "buy", 180, self.quote(depth=200))
        self.assertEqual(
            self.book.submit("concentrated", "buy", 60, self.quote())["reason"],
            "concentration_limit",
        )
        cheap = self.quote(bid=1, ask=3)
        self.assertEqual(
            self.book.submit("gap", "buy", 1, cheap)["reason"], "drawdown_limit"
        )
        self.assertEqual(
            self.book.submit("reduce", "sell", 1, cheap)["status"], "filled"
        )

    def test_verified_audit_and_venue_evidence(self):
        self.book.demo("fill")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM venue_receipts")
        with self.assertRaisesRegex(IntegrityError, "venue_receipt_mismatch"):
            self.book.control("reconcile")
        self.assertTrue(Ledger(self.path).state()["reconciliation_required"])
        self.assertEqual(
            self.book.demo("after-mismatch")["reason"], "reconciliation_required"
        )
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE paper_events SET digest='changed' WHERE id=2")
        with self.assertRaisesRegex(IntegrityError, "audit_chain_mismatch"):
            Ledger(self.path)

    def test_micro_account_separate_and_reopen(self):
        path = self.path.with_name("micro.sqlite")
        micro = Ledger(path, profile="micro")
        self.assertEqual(micro.state()["initial_chf"], 95)
        self.assertEqual(micro.demo("first")["status"], "filled")
        with self.assertRaisesRegex(ValueError, "profile mismatch"):
            Ledger(path)


if __name__ == "__main__":
    unittest.main()
