"""Regression tests for independent, non-bypassable paper loss limits."""

import unittest
import tempfile
from pathlib import Path
from dataclasses import replace
from decimal import Decimal as D

from paper_trading.portfolio_risk import Session
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book
from paper_trading.v2_risk import veto


class AutonomousRiskTests(unittest.TestCase):
    def setUp(self):
        self.book = Book(D("1"), D("1.0001"), D("100"), D("100"), 100, 100, 100)
        self.args = dict(
            book=self.book, now=100, side="buy", quantity=1, held=20,
            gross=100, fee=1, cash=100_000, equity=100_000,
            projected=100_000, peak=100_000, day_open=100_000,
            exposure=1_000, halted=False, autonomous=True,
        )
        self.session = Session("2026-12-08", 100_000, 100_000, 100_000, None, 100_000)

    def test_autonomous_buy_still_respects_peak_and_daily_loss(self):
        self.assertEqual(veto(**dict(self.args, projected=90_000)), "drawdown_limit")
        self.assertEqual(veto(**dict(self.args, projected=95_000)), "daily_loss_limit")
        self.assertIsNone(veto(**dict(self.args, projected=99_000)))
        self.assertEqual(veto(**dict(self.args, cash=10)), "insufficient_cash")

    def test_loss_stops_do_not_block_orderly_sell(self):
        self.assertIsNone(veto(**dict(self.args, side="sell", projected=85_000)))
        self.assertEqual(veto(**dict(self.args, side="sell", quantity=21, projected=85_000)), "short_disabled")
        self.assertEqual(veto(**dict(self.args, side="sell", halted=True)), "emergency_stop")

    def test_autonomous_session_limits_and_reductions(self):
        self.assertEqual(self.session.gate("buy", 98_000, 90_000, autonomous=True), "session_loss_projected")
        self.assertIsNone(self.session.gate("sell", 90_000, 92_000, autonomous=True))
        self.assertIsNone(self.session.gate("buy", 99_000, 1, autonomous=True))
        stopped = replace(self.session, stopped_at=101.0)
        self.assertEqual(stopped.gate("buy", 100_000, 100_000, autonomous=True), "session_loss_stop")
        self.assertIsNone(stopped.gate("sell", 90_000, 95_000, autonomous=True))

    def test_preflight_guards_before_autonomous_scanner(self):
        engine = Engine.__new__(Engine)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        engine.directory = Path(tmp.name)
        engine.autonomous_paper = True
        account = dict(halted=False, peak=100_000, day_open=100_000, risk_session=self.session)
        preflight = lambda side, eq, row: engine._preflight_stop(side, row, False, eq, 50_000, None, None, None)
        self.assertEqual(preflight("buy", 95_000, account), "daily_loss_limit")
        self.assertIsNone(preflight("sell", 95_000, account))
        self.assertEqual(preflight("buy", 99_000, dict(account, risk_session=replace(self.session, stopped_at=12))), "session_loss_stop")
        self.assertIsNone(preflight("buy", 99_000, account))


if __name__ == "__main__":
    unittest.main()
