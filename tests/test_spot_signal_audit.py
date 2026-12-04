import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

from paper_trading.universe_strategy import UniverseStrategy, parse_bars
from paper_trading.v2_market import Book
from paper_trading.v2_opportunities import scan
from paper_trading.v2_sizing import amount


class CausalSpotSignals(unittest.TestCase):
    def test_published_volume_and_completion_across_three_venues(self):
        raw_kraken = {
            "result": {
                "X": [
                    [300, 1, 1, 1, 1, 0, 0, 0],
                    [600, 1, 1, 1, 1, 1, 100, 2],
                    [900, 1, 1, 1, 1, 1, 100, 2],
                ]
            }
        }
        gate = [
            [300, "0", 1, 1, 1, 1, 0, "true"],
            [600, "100", 1, 1, 1, 1, 100, "true"],
            [900, "100", 1, 1, 1, 1, 100, "false"],
        ]
        mexc = [
            [300000, 1, 1, 1, 1, 0, 600000, 0],
            [600000, 1, 1, 1, 1, 100, 900000, 100],
            [900000, 1, 1, 1, 1, 100, 1200000, 100],
            [600001, 1, 1, 1, 7, 100, 900000, 100],
            [600000, 1, 1, 1, 7, 100, 899000, 100],
        ]
        for venue, raw in (("kraken", raw_kraken), ("gate", gate), ("mexc", mexc)):
            self.assertEqual(
                parse_bars(venue, raw, 903, "X", include_activity=True),
                [(600, 1, 903, False), (900, 1, 903, True)],
            )

    def test_older_rows_without_activity_and_closed_bar_without_trade_cannot_support_new_buy(
        self,
    ):
        row = {
            "market_key": "kraken:SCRTUSD",
            "venue": "kraken",
            "market_id": "SCRTUSD",
            "quote": "USD",
        }
        prices = [0.0031, 0.0032, 0.0033, 0.0033, 0.00338, 0.00338]
        now = 300 * 100 + 0.5
        candles = [(300 * (95 + i), p, now) for i, p in enumerate(prices)]
        book = Book(D(".00339"), D(".00341"), D(10000), D(10000), now, now, now)
        with tempfile.TemporaryDirectory() as tmp:
            worker = UniverseStrategy(
                SimpleNamespace(directory=Path(tmp), cost_guard=True),
                fetch=lambda *args: candles,
                clock=lambda: now,
            )
            for traded in (None, [1, 1, 1, 1, 0, 0]):
                if traded:
                    candles[:] = [
                        (*r, active) for r, active in zip(candles, traded, strict=True)
                    ]
                    worker.due.clear()
                bars, act = worker.bars(row, include_activity=True)
                self.assertEqual(len(bars), 6)
                sample = {
                    "row": row,
                    "book": book,
                    "native": book.mid,
                    "bars": bars,
                    "trade_activity": act,
                    "source": "Kraken",
                }
                proposal, out = worker.screen(row["market_key"], sample, {}, now)
                self.assertIsNone(proposal)
                self.assertEqual(out["status"], "velas_sin_negociacion_confirmada")
            with closing(sqlite3.connect(worker.path)) as db:
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM bars").fetchone()[0], 6
                )
                self.assertEqual(
                    db.execute("SELECT SUM(traded) FROM bar_activity").fetchone()[0], 4
                )

    def decision(self, hist, mid, side, guard, units=0, **more):
        p = D(str(mid))
        book = Book(p - D(".005"), p + D(".005"), D(500), D(500), 123, 123, 123)
        return scan(
            "TEST",
            hist,
            book,
            now=123,
            signal=side,
            cash_chf=8000,
            equity_chf=10000,
            held_units=units,
            can_buy=True,
            legs=2,
            cost_guard=True,
            confirm_signal_cost=guard,
            **more,
        )["selected"]

    def test_buying_a_reversal_and_selling_noise_fail_while_momentum_and_physical_exit_remain(
        self,
    ):
        up = list(range(82, 114))
        down_with_plateau = [130 - i for i in range(24)] + [
            105,
            104,
            103,
            102,
            102,
            102,
            102,
            102,
        ]
        self.assertIsNotNone(self.decision(up, 111.8, "buy", False))
        self.assertIsNone(self.decision(up, 111.8, "buy", True))
        self.assertIsNotNone(self.decision(up, 114, "buy", True))
        self.assertIsNotNone(
            self.decision(down_with_plateau, 101.97, "sell", False, units=10)
        )
        self.assertIsNone(
            self.decision(down_with_plateau, 101.97, "sell", True, units=10)
        )
        self.assertIsNotNone(
            self.decision(
                down_with_plateau, 101.97, "sell", True, units=10, physical_target_pct=0
            )
        )
        self.assertIsNotNone(
            self.decision(list(range(132, 100, -1)), 100, "sell", True, units=10)
        )

    def test_rounding_each_split_leg_never_pools_minimum_fees(self):
        book = Book(D(1), D("1.001"), D(100), D(100), 123, 123, 123)
        lot = 100_000_000
        split = sum(amount(book, side, lot, legs=2)[2] for side in ("buy", "sell")) * 4
        combined = sum(
            amount(book, side, lot * 4, legs=2)[2] for side in ("buy", "sell")
        )
        self.assertEqual((split, combined), (80, 20))
