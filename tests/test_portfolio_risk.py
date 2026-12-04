import concurrent.futures
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from backend.identity import Denied
from paper_trading.portfolio_risk import Session, spendable_cash
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book
from tests.test_v2_engine import Frames, Advisor


class SharedPortfolioRiskTests(unittest.TestCase):
    def setUp(self):
        context = tempfile.TemporaryDirectory()
        self.addCleanup(context.cleanup)
        self.path = Path(context.name)
        self.tape = Frames()
        self.clock = lambda: self.tape.now
        self.engine = Engine(self.path, Advisor(), feed=self.tape, clock=self.clock)
        self.engine.step()
        self.prices = {}

    def quote(self, key):
        venue, symbol = key.split(":")
        base = symbol.removesuffix("CHF")
        mid = self.prices.get(base, D("100"))
        at = self.clock()
        b = Book(mid*D(".99999"), mid*D("1.00001"), D("100000"), D("100000"), at, at, at)
        return dict(venue=venue, market_key=key, market_id=symbol, base=base, quote="CHF",
                    native_depth=b.record(), source="test"), b

    def test_independent_tickets_cannot_race_shared_limit_and_reductions_still_settle(self):
        orders = self.engine.market_orders
        with patch.object(orders, "quote_book", side_effect=self.quote):
            for i, key in enumerate(("gate:ACHF", "mexc:BCHF", "kraken:CCHF")):
                ticket = orders.preview(key, "buy", "10")
                orders.execute(key, "buy", "10", f"initial-{i}", ticket["quote_id"])
            keys = ("gate:DCHF", "mexc:ECHF")
            tickets = [orders.preview(k, "buy", "6")["quote_id"] for k in keys]
            def settle(i):
                try:
                    orders.execute(keys[i], "buy", "6", f"racing-{i:02}", tickets[i])
                    return "filled"
                except Denied as exc:
                    return exc.reason
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                results = list(pool.map(settle, range(2)))
            self.assertEqual(results.count("filled"), 1)
            self.assertTrue(any("40 %" in r for r in results))
            ticket = orders.preview("gate:ACHF", "sell", "10")
            orders.execute("gate:ACHF", "sell", "10", "reduce-001", ticket["quote_id"])
            state = self.engine.state()
            self.assertLess((state["equity_chf"] - state["cash_chf"]) / state["equity_chf"], .4)
        self.engine._verify()

    def test_observed_external_breach_is_durable_across_recovery_funding_restart_and_accounts(self):
        self.engine.fund("BTC", "0.1", "deposit-asset")
        key = "kraken:BTCCHF"
        self.prices["BTC"] = D("47500")
        with patch.object(self.engine.market_orders, "quote_book", side_effect=self.quote):
            with self.assertRaisesRegex(Denied, "sesión"):
                self.engine.market_orders.preview(key, "buy", "0.01")
        self.prices["BTC"] = D("50000")
        restarted = Engine(self.path, Advisor(), feed=self.tape, clock=self.clock)
        restarted.fund("CHF", "500", "deposit-cash")
        with patch.object(restarted.market_orders, "quote_book", side_effect=self.quote):
            with self.assertRaisesRegex(Denied, "sesión"):
                restarted.market_orders.preview("gate:NEWCHF", "buy", "1")
            ticket = restarted.market_orders.preview(key, "sell", "0.01")
            restarted.market_orders.execute(key, "sell", "0.01", "reduce-btc-01", ticket["quote_id"])
            with restarted._conn() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM risk_sessions WHERE stopped_at IS NOT NULL").fetchone()[0], 1)
            self.tape.now += 86400
            self.assertTrue(restarted.market_orders.preview("gate:NEWCHF", "buy", "1")["quote_id"])
        other = Engine(self.path / "other", Advisor(), feed=self.tape, clock=self.clock)
        with patch.object(other.market_orders, "quote_book", side_effect=self.quote):
            self.assertTrue(other.market_orders.preview("gate:NEWCHF", "buy", "1")["quote_id"])

    def test_native_cycle_racing_an_external_order_obeys_the_same_chf_reserve(self):
        orders = self.engine.market_orders
        with patch.object(orders, "quote_book", side_effect=self.quote):
            for idx, k in enumerate(("gate:ACHF", "mexc:BCHF", "gate:CCHF")):
                token = orders.preview(k, "buy", "10")["quote_id"]
                orders.execute(k, "buy", "10", f"open-{idx:03}", token)
            ticket = orders.preview("mexc:DCHF", "buy", "8")["quote_id"]
            self.tape.now += 1
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                core = pool.submit(self.engine.step)
                cross = pool.submit(orders.execute, "mexc:DCHF", "buy", "8", "together-1", ticket)
                core.result()
                try:
                    cross.result()
                except Denied as exc:
                    self.assertIn("40 %", exc.reason)
        state = self.engine.state()
        self.assertGreater(state["aggregate_risk"]["non_chf_chf"], 3000)
        self.assertLessEqual(state["aggregate_risk"]["non_chf_chf"] / state["equity_chf"], .4)
        self.engine._verify()

    def test_risk_continuity_for_legacy_opening_and_projected_loss_does_not_latch(self):
        s = Session("D", 10_000, 10_000, 10_000, None, 10_000)
        self.assertEqual(s.gate("buy", 9800, 9000), "session_loss_projected")
        self.assertIsNone(s.stopped_at)
        self.assertEqual(spendable_cash(10000, 6400), 400)
        self.assertEqual(s.gate("buy", 10000, 6000), None)
        self.assertEqual(s.gate("buy", 10000, 5999), "portfolio_exposure_limit")
        self.assertIsNone(s.observe(9800, 1).gate("sell", 9700, 3000))
        with self.engine._conn(True) as db:
            db.execute("DELETE FROM risk_sessions")
            db.execute("UPDATE portfolio SET day_open=1040000")
        restarted = Engine(self.path, Advisor(), feed=self.tape, clock=self.clock)
        self.tape.now += 1
        restarted.step()
        with restarted._conn() as db:
            row = db.execute("SELECT opening_equity,high,stopped_at FROM risk_sessions").fetchone()
            self.assertEqual((row[0], row[1]), (1040000, 1040000))
            self.assertIsNotNone(row[2])
