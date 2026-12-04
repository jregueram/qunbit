import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from paper_trading import v2_bars, v2_history
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import PAIRS, Book, stamp
from paper_trading.v2_opportunities import scan
from paper_trading.v2_stream import WS_SOURCE, StreamingBooks
from tests.test_v2_engine import Advisor, Frames


class ScannerTest(unittest.TestCase):
    def test_cash_limited_order_reserves_each_rounded_fee_and_fills_the_lot(self):
        from paper_trading.v2_sizing import purchase_budget, size_order

        for legs in (1, 2):
            for cash in (0, 5, 10, 104, 4999, 5005, 5010, 5011, 20022, 40000):
                with self.subTest(legs=legs, cash=cash):
                    gross = purchase_budget(90000, cash, legs)
                    def debit(g):
                        return g + legs * max(5, (g + 999) // 1000)
                    if gross:
                        self.assertLessEqual(debit(gross), cash)
                    self.assertGreater(debit(gross + 1), cash)
            plan = size_order(self.book, "buy", .12, cash=40000, equity=1000000,
                              held=0, quantity_step="0.001", legs=legs)
            self.assertIsNone(plan.reason)
            self.assertLessEqual(plan.gross + plan.fee, 40000)
            self.assertGreater(plan.gross + plan.fee, 39985)

    def setUp(self):
        self.book = Book(D(100), D("100.01"), D(1000), D(1000), 100, 100, 100)
        self.args = {
            "now": 100,
            "signal": "buy",
            "cash_chf": 9999,
            "equity_chf": 10000,
            "held_units": 0,
            "can_buy": True,
        }
        self.hist = [float(i) for i in range(50, 82)]

    def test_bbo_burst_does_not_replace_closed_analysis_bars(self):
        with tempfile.TemporaryDirectory() as tmp:
            frames, advisor = Frames(), Advisor()
            engine = Engine(tmp, advisor, feed=frames, clock=lambda: frames.now)
            first_end = int(frames.now // 300) * 300
            with patch.object(frames, "warmup", wraps=frames.warmup) as fetch:
                # More events than every scan window, all in the same time bucket.
                for _ in range(48):
                    frames.now += 0.2
                    engine.step()
                self.assertEqual(fetch.call_count, 1)
                state = engine._state(history=True)
                self.assertEqual(len(state["history"]["BTC"]), 9)
                self.assertEqual(
                    state["history"]["BTC"][:-1],
                    [float(frames.mid["BTC"] * D(90 + i) / 100) for i in range(8)],
                )
                profile = state["screen"]["BTC"]["history"]
                self.assertEqual(profile["last_close_at"], stamp(first_end))
                self.assertEqual(profile["first_close_at"], stamp(first_end - 7 * 300))
                frames.now = first_end + 301
                engine.step()
                self.assertEqual(fetch.call_count, 2)
                self.assertEqual(
                    engine.state()["screen"]["BTC"]["history"]["last_close_at"],
                    stamp(first_end + 300),
                )
            self.assertEqual(
                Engine(tmp, advisor, feed=frames, clock=lambda: frames.now)._state(
                    history=True
                )["history"],
                engine._state(history=True)["history"],
            )

    def test_closed_bar_availability_gaps_and_migration_are_causal(self):
        with tempfile.TemporaryDirectory() as tmp:
            frames = Frames()
            engine = Engine(tmp, Advisor(), feed=frames, clock=lambda: frames.now)
            t = int(frames.now // 300) * 300
            with engine._conn(True) as db:
                source = "isolated"
                v2_bars.store(
                    db,
                    source,
                    {
                        "BTC": [
                            (t - 900, "13"),
                            (t - 600, "14"),
                            (t, "15"),
                            (t + 300, "1000"),
                        ]
                    },
                    t + 5,
                )
                self.assertEqual(v2_bars.windows(db, source, t + 4)["BTC"], [])
                self.assertEqual(
                    v2_bars.windows(db, source, t + 5)["BTC"], [(t, 15, t + 5)]
                )
                # The missing interval becomes usable only once subsequently received.
                v2_bars.store(db, source, {"BTC": [(t - 300, "16"), (t, "99")]}, t + 10)
                self.assertEqual(
                    [x[1] for x in v2_bars.windows(db, source, t + 8)["BTC"]], [15]
                )
                self.assertEqual(
                    [x[1] for x in v2_bars.windows(db, source, t + 10)["BTC"]],
                    [13, 14, 16, 15],
                )
                self.assertEqual(v2_bars.windows(db, source, t + 331)["BTC"], [])
                db.execute("INSERT INTO seed VALUES(?,?)", ("BTC", f'[[{t},"88"]]'))
                db.execute("DELETE FROM stats_migrations WHERE version=3")
            frames.now = t + 15
            engine.step()
            with engine._conn(True) as db:
                # The first confirmed historical cycle bounds seed availability.
                from paper_trading.v2_market import OHLC_SOURCE

                db.execute("UPDATE cycles SET source=?", (WS_SOURCE,))
                v2_bars.migrate(db)
                self.assertEqual(v2_bars.windows(db, OHLC_SOURCE, t + 14)["BTC"], [])
                self.assertEqual(
                    v2_bars.windows(db, OHLC_SOURCE, t + 15)["BTC"], [(t, 88, t + 15)]
                )
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM fills").fetchone()[0], 0
                )

    def test_scanner_unique_intents_and_selection(self):
        obj = scan("BTC", self.hist, self.book, **self.args)
        self.assertEqual(obj["candidates"], 4 * 6 * 7)
        self.assertEqual(obj["unique_feasible"], 7)
        self.assertEqual(obj["selected"]["target_fraction"], 0.12)
        self.assertEqual(obj["selected"]["side"], "buy")
        self.assertGreater(
            obj["selected"]["edge_pct"], obj["selected"]["roundtrip_cost_pct"]
        )
        small = Book(D(100), D("100.01"), D("0.1"), D("0.1"), 100, 100, 100)
        partial = scan("BTC", self.hist, small, **self.args)
        self.assertEqual(partial["unique_feasible"], 1)
        self.assertAlmostEqual(partial["selected"]["notional_chf"], 10.001)
        for override in (
            {"can_buy": False},
            {"signal": "hold"},
            {"now": 161},
            {"now": 99.99},
            {"cash_chf": 0},
        ):
            out = scan("BTC", self.hist, self.book, **(self.args | override))
            self.assertIsNone(out["selected"])
            self.assertEqual(out["unique_feasible"], 0)
            self.assertEqual(sum(out["rejected"].values()), 168)
        no_edge = scan("BTC", [100.005] * 32, self.book, **self.args)
        self.assertIsNone(no_edge["selected"])

    def test_scanner_rejects_small_target_and_uses_actual_fill_costs(self):
        from paper_trading.v2_sizing import amount, size_order, round_trip_cost
        from paper_trading.v2_market import SCALE

        # All seven target gaps are below the 20 CHF entry threshold, even with ample edge.
        close = scan(
            "BTC",
            self.hist,
            self.book,
            **(self.args | {"equity_chf": 1000, "held_units": "1.10"}),
        )
        self.assertEqual(close["unique_feasible"], 0)
        self.assertIsNone(close["selected"])
        self.assertGreater(close["rejected"]["size"], 0)
        # Residual below one franc is closed as a whole; quantity and costs agree with the ledger.
        plan = size_order(
            self.book, "sell", 0.01, cash=0, equity=1000000, held=100500000
        )
        self.assertEqual(plan.qty, 100500000)
        sale = scan(
            "BTC",
            self.hist,
            self.book,
            **(self.args | {"signal": "sell", "held_units": "1.005"}),
        )
        chosen = sale["selected"]
        self.assertIsNotNone(chosen)
        self.assertEqual(sale["unique_feasible"], 1)
        self.assertEqual(D(chosen["quantity"]) * SCALE, plan.qty)
        self.assertEqual(
            (chosen["gross_chf"], chosen["fee_chf"]), (plan.gross / 100, plan.fee / 100)
        )
        _, buy_gross, buy_fee = amount(self.book, "buy", plan.qty)
        modeled = (buy_gross + buy_fee - plan.gross + plan.fee) / 100
        self.assertGreaterEqual(
            round_trip_cost(self.book, "sell", plan)
            * float(D(plan.qty) * self.book.mid / SCALE)
            + 1e-10,
            modeled,
        )

    def test_selected_amount_and_charge_match_actual_transaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            frames, advisor = Frames(), Advisor()
            engine = Engine(tmp, advisor, feed=frames, clock=lambda: frames.now)
            engine.step()
            frames.now += 1
            state = engine.step()
            self.assertTrue(state["orders"])
            for order in state["orders"]:
                selected = state["screen"][order["asset"]]["selected"]
                for field in ("quantity", "gross_chf", "fee_chf"):
                    self.assertEqual(selected[field], order[field])

    def test_stream_causal_clock_and_heartbeat(self):
        feed = StreamingBooks()
        feed._connected = True

        def emit(asset, market, received):
            feed._on_frame(
                {
                    "channel": "ticker",
                    "data": [
                        {
                            "symbol": asset + "/CHF",
                            "timestamp": stamp(market),
                            "bid": "100",
                            "ask": "100.1",
                            "bid_qty": "2",
                            "ask_qty": "1",
                        }
                    ],
                },
                received,
            )

        for a in PAIRS:
            emit(a, 100, 100)
        for a in PAIRS:
            emit(a, 100.3, 100.1)
        emit("BTC", 99.9, 100.11)  # late delivery
        with patch("paper_trading.v2_stream.time.time", return_value=100.15):
            self.assertTrue(all(b.bid_at == 100 for b in feed.latest().values()))
        with patch("paper_trading.v2_stream.time.time", return_value=100.31):
            self.assertTrue(
                all(
                    b.bid_at == 100.3 and b.received_at == 100.1
                    for b in feed.latest().values()
                )
            )
        with self.assertRaises(ValueError):
            emit("BTC", 114, 101)
        feed._on_frame({"channel": "heartbeat"}, 170)
        with (
            patch("paper_trading.v2_stream.time.time", return_value=170),
            patch(
                "paper_trading.v2_market.PublicBooks.snapshot",
                return_value={"rest": True},
            ),
        ):
            self.assertIsNone(feed.latest())
            self.assertEqual(feed.snapshot(), {"rest": True})
            self.assertIn("REST", feed.source)

    def test_totals_after_compaction_migration_and_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            frames = Frames()
            frames.source = (
                WS_SOURCE  # isolated test database; exercise production classification
            )
            advisor = Advisor()

            def engine():
                return Engine(directory, advisor, feed=frames, clock=lambda: frames.now)

            e = engine()
            for _ in range(3):
                frames.now += 1
                e.step()
            before = e.stats()["lifetime"]
            self.assertEqual(
                (before["decision_count"], before["buys"], before["sells"]), (12, 4, 0)
            )
            self.assertGreater(before["opportunity_count"], 0)
            self.assertEqual(
                before["pnl_chf"],
                round(before["equity_chf"] - before["capital_chf"], 2),
            )
            with e._conn(True) as db:
                db.execute("DELETE FROM history")
                db.execute("DELETE FROM stats_migrations")  # mimic a pre-migration DB
                db.execute(
                    "DELETE FROM scans WHERE cycle=1"
                )  # old version had no scan before startup
            e = engine()
            migrated = e.stats()["lifetime"]
            self.assertEqual(migrated["scanned_cycles"], 2)
            self.assertEqual(migrated["fills"], before["fills"])
            self.assertEqual(migrated["cycles"], before["cycles"])
            self.assertEqual(
                migrated["opportunity_count"],
                before["opportunity_count"] - sum(3 * 4 * 7 for a in PAIRS),
            )
            with e._conn(True) as db:
                v2_history.compact(db, frames.now + 7200, 42)
                self.assertEqual(
                    db.execute("SELECT id FROM cycles ORDER BY id").fetchall()[0][0], 2
                )
            # Latest 40 snapshots are always retained at actual runtime.
            self.assertEqual(e.orders()[0]["cycle"], 2)
            self.assertEqual(engine().stats()["lifetime"], migrated)
            e = engine()
            frames.source = "Cotizaciones artificiales isoladas"
            frames.now += 1
            e.step()
            mixed = e.stats()["lifetime"]
            self.assertEqual(mixed["cycles"], 3)
            self.assertIsNone(mixed["pnl_chf"])

    def test_no_fill_with_market_clock_ahead_even_by_milliseconds(self):
        with tempfile.TemporaryDirectory() as tmp:
            frames = Frames()
            advisor = Advisor()
            e = Engine(tmp, advisor, feed=frames, clock=lambda: frames.now)
            e.step()
            frames.now += 1
            frames.age = -0.015
            self.assertEqual(e.step()["fill_count"], 0)
            frames.now += 1
            frames.age = 0.01
            s = e.step()
            self.assertGreater(s["fill_count"], 0)
            for o in s["orders"]:
                self.assertLessEqual(max(o["bid_at"], o["ask_at"]), o["at"])
