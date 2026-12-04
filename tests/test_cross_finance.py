"""Independent financial checks on public ledger receipts and CHF accounting."""

import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from backend.ledger import Ledger
from brokers.simulator.venue import Quote


class IndependentFinance(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "micro.db"
        self.book = Ledger(self.path, profile="micro")

    def order(self, key, side, quantity, bid, ask, depth=20):
        return self.book.submit(
            key, side, quantity, Quote(bid, ask, datetime.now(timezone.utc), depth)
        )

    def test_post_fill_concentration_uses_equity_after_costs(self):
        self.assertEqual(self.order("entry", "buy", 1, 1180, 1180)["status"], "filled")
        # 2 x CHF 11.80 is below 25% of 94.94 but above 25% of 93.08.
        receipt = self.order("wide", "buy", 1, 1000, 1360)
        self.assertEqual(receipt["reason"], "concentration_limit")
        self.assertEqual(self.book.state()["positions"][0]["quantity"], 1)

    def test_order_itself_cannot_breach_day_loss(self):
        # Order below the size cap, but spread alone would lose CHF 7.50.
        receipt = self.order("wide", "buy", 1, 1, 1501)
        self.assertEqual(receipt["reason"], "daily_loss_limit")
        self.assertEqual(self.book.state()["cash_chf"], 95)

    def test_cash_flows_and_cost_basis_partial_disposals(self):
        # Independent expected fills at touch +/- one cent, including min 5 cent commission.
        cash = Decimal("95.00")
        positions = 0
        for key, side, requested, bid, ask, depth, expected_filled in [
            ("A", "buy", 4, 195, 205, 3, 3),
            ("B", "buy", 2, 295, 305, 8, 2),
            ("C", "sell", 4, 270, 274, 3, 3),
            ("D", "sell", 2, 231, 234, 2, 2),
        ]:
            receipt = self.order(key, side, requested, bid, ask, depth)
            self.assertEqual(receipt["filled_quantity"], expected_filled)
            nominal = (
                Decimal(expected_filled)
                * Decimal(ask + 1 if side == "buy" else bid - 1)
                / 100
            )
            sign = 1 if side == "buy" else -1
            cash -= sign * nominal + Decimal("0.05")
            positions += sign * expected_filled
            state = Ledger(self.path, profile="micro").state()
            self.assertEqual(Decimal(str(state["cash_chf"])), cash)
            mark = Decimal((bid + ask) // 2) / 100
            self.assertEqual(Decimal(str(state["equity_chf"])), cash + positions * mark)
            unrealized = Decimal("0")
            if positions:
                unrealized = positions * mark - Decimal(
                    str(state["positions"][0]["cost_basis_chf"])
                )
            self.assertEqual(
                Decimal(str(state["net_pnl_chf"])),
                Decimal(str(state["realized_pnl_chf"])) + unrealized,
            )
        self.assertEqual(state["positions"], [])
        self.assertEqual(state["commission_chf"], 0.2)
