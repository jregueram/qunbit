import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from decimal import ROUND_UP
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from paper_trading.v2_market import Book
from paper_trading.weekly_forward import DAY, PAIRS, WeeklyForward, daily_closes
from strategies.weekly_trend import rebalance, target

MON = int(datetime(2026, 12, 7, tzinfo=UTC).timestamp())
TUE = MON + DAY


class WeeklyForwardTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.now = MON + 10
        self.depth_usd = D(1000000)
        self.scale = {}
        self.native_books = None
        self.prices = self.closes
        self.book_calls = 0
        self.study = self.open()

    def open(self):
        return WeeklyForward(
            self.directory,
            closes=lambda d: self.prices(d),
            books=self.books,
            clock=lambda: self.now,
        )

    def closes(self, day):
        end = self.scale.get(day, D(100))
        return {s: [end * D(200 + i) / 380 for i in range(181)] for s in PAIRS}

    def books(self):
        self.book_calls += 1
        now = self.now
        fx = Book(D(".80"), D(".82"), self.depth_usd, self.depth_usd, now, now, now)
        native = {s: Book(D(99), D(101), D(2), D(2), now, now, now) for s in PAIRS}
        if self.native_books:
            self.native_books(native)
        return fx, native

    def rows(self, query):
        with closing(sqlite3.connect(self.study.path)) as db:
            return db.execute(query).fetchall()

    def test_closed_series_fx_and_kraken_open_candle(self):
        def kraken(_, args):
            sym = args["pair"]
            n = ".80" if sym == "USDCHF" else "100"
            rows = [[MON - (181 - i) * DAY, 0, 0, 0, n] for i in range(181)]
            rows.append([MON, 0, 0, 0, "999999"])
            return {"error": [], "result": {sym: rows, "last": MON}}

        with patch("paper_trading.weekly_forward.request_json", side_effect=kraken):
            self.prices = daily_closes
            self.study.step()
        [(targets, marks)] = self.rows("SELECT targets,markets FROM observations")
        self.assertEqual(set(json.loads(marks).values()), {"80.00"})
        self.assertEqual(set(json.loads(targets).values()), {0.0})
        evidence = json.loads(self.rows("SELECT evidence FROM daily_inputs")[0][0])
        self.assertEqual(evidence["last_end"] - evidence["first_end"], 180 * DAY)
        self.assertEqual(evidence["closes"]["FX"], ["0.80"] * 181)

        def missing(url, args):
            result = kraken(url, args)
            result["result"][args["pair"]].pop(23)
            return result

        with (
            patch("paper_trading.weekly_forward.request_json", side_effect=missing),
            self.assertRaises(ValueError),
        ):
            daily_closes(MON)

    def test_weekly_rule_and_invalid_histories(self):
        self.assertIsNone(target([1.0] * 180))
        self.assertIsNone(target([1.0] * 180 + [float("nan")]))
        self.assertEqual(target([1.0] * 181), 0.0)
        self.assertEqual(target([100.0 + i / 10 for i in range(181)]), 0.10)
        self.assertFalse(rebalance(0.09, 0.10))
        self.assertTrue(rebalance(0.01, 0))

    def test_restart_no_late_signal_and_window_ends(self):
        self.now = TUE + 5
        self.study.step()  # First boot Tuesday cannot reconstruct Monday's decision.
        self.now = MON + 7 * DAY + 3600
        self.open().step()
        self.now = TUE + 7 * DAY + 899
        self.open().step()  # Monday's data had not been observed for a full day.
        self.now = MON + 14 * DAY + 10
        self.open().step()
        self.now = TUE + 14 * DAY + 900
        self.open().step()  # The execution window ended while the process was offline.
        self.assertEqual(self.book_calls, 0)
        self.assertEqual(self.rows("SELECT * FROM weekly_results"), [])

    def test_future_or_stale_raw_book_cannot_hide_behind_fx(self):
        self.study.step()
        self.now = TUE + 11
        for field, stamp in (
            ("bid_at", self.now + 1),
            ("ask_at", self.now - 61),
            ("received_at", self.now + 1),
            ("received_at", None),
        ):
            with self.subTest(field=field, stamp=stamp):
                self.native_books = lambda n, field=field, stamp=stamp: n.update(
                    BTC=replace(n["BTC"], **{field: stamp})
                )
                self.open().step()
                self.assertEqual(self.rows("SELECT * FROM weekly_results"), [])

    def test_subsequent_close_replay_and_passive_benchmark(self):
        self.scale[TUE] = D(400)  # Deliberately far from Tuesday's executable prices.
        self.study.step()
        self.now = TUE + 9
        self.study.step()
        self.assertEqual(self.book_calls, 0)
        self.now += 3
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda study: study.step(), (self.study, self.open())))
        results = self.rows("SELECT fills,books FROM weekly_results")
        self.assertEqual(len(results), 1)
        orders, evidence = map(json.loads, results[0])
        self.assertEqual(orders["trend"], orders["passive"])
        self.assertEqual(len(orders["trend"]), 6)
        self.assertEqual(evidence["USDCHF"]["ask"], "0.82")
        for fill in orders["trend"]:
            self.assertEqual(D(fill["units"]), 2)
            price = D(101) * D(".82") * D("1.0015") ** 2
            self.assertEqual(D(fill["price_chf"]), price)
            self.assertEqual(
                D(fill["chf"]), (2 * price).quantize(D(".01"), rounding=ROUND_UP)
            )
        self.assertEqual(
            self.study.status["equity_at_daily_close_chf"],
            {"trend": 10000.0, "passive": 10000.0},
        )
        self.assertEqual(
            self.study.status["observed_pnl_at_close_chf"],
            {"trend": None, "passive": None},
        )
        self.now += DAY
        self.scale[TUE + DAY] = D(125)
        restored = self.open()
        restored.step()
        expected = 10000 - sum(D(o["chf"]) for o in orders["trend"]) + D(125) * 12
        self.assertEqual(
            restored.status["equity_at_daily_close_chf"]["trend"], float(expected)
        )
        self.assertEqual(
            restored.status["observed_pnl_at_close_chf"]["passive"],
            float(expected - 10000),
        )
        self.now = MON + 7 * DAY + 10
        self.open().step()
        self.now += DAY + 2
        self.open().step()
        second = json.loads(
            self.rows("SELECT fills FROM weekly_results ORDER BY end")[1][0]
        )
        self.assertNotIn("passive", second)
        self.assertTrue(second["trend"])
        self.assertEqual(self.rows("SELECT count(*) FROM weekly_results"), [(2,)])

    def test_fx_depth_limited_in_actual_settled_usd(self):
        self.study.step()
        self.now = TUE + 20
        self.depth_usd = D(250)
        self.study.step()
        [(raw,)] = self.rows("SELECT fills FROM weekly_results")
        for fills in json.loads(raw).values():
            used = sum(D(f["units"]) * 101 * D("1.0015") for f in fills)
            self.assertLessEqual(used, self.depth_usd)
            self.assertGreater(used, self.depth_usd - D(".00001"))
            self.assertEqual(used, sum(D(f["usd_settlement"]) for f in fills))
            self.assertEqual(len(fills), 2)

    def test_exit_settles_at_dated_bid_without_shorting(self):
        self.study.step()
        self.now = TUE + 20
        self.study.step()
        passive_before = self.rows(
            "SELECT cash,positions FROM accounts WHERE name='passive'"
        )
        self.now = MON + 7 * DAY + 10
        self.prices = lambda _: {s: [D(100)] * 181 for s in PAIRS}
        self.study.step()
        self.now += DAY + 2
        self.study.step()
        [(raw,)] = self.rows(
            "SELECT fills FROM weekly_results ORDER BY end DESC LIMIT 1"
        )
        fills = json.loads(raw)["trend"]
        self.assertEqual(len(fills), 6)
        bid = D(99) * D(".80") * D(".9985") ** 2
        self.assertTrue(
            all(f["side"] == "sell" and D(f["price_chf"]) == bid for f in fills)
        )
        [(positions,)] = self.rows("SELECT positions FROM accounts WHERE name='trend'")
        self.assertTrue(all(D(q) == 0 for q in json.loads(positions).values()))
        self.assertEqual(
            self.rows("SELECT cash,positions FROM accounts WHERE name='passive'"),
            passive_before,
        )

    def test_slow_fetch_finishing_outside_window_leaves_no_fill(self):
        self.study.step()
        self.now = TUE + 850
        self.native_books = lambda _: setattr(self, "now", TUE + 901)
        self.study.step()
        self.assertEqual(self.rows("SELECT * FROM weekly_results"), [])

    def test_tuesday_ohlc_outage_does_not_cancel_precommitted_decision(self):
        self.study.step()
        self.now = TUE + 12

        def fail(_):
            raise OSError("daily OHLC unavailable")

        self.prices = fail
        with self.assertRaises(OSError):
            self.study.step()
        self.assertEqual(self.rows("SELECT count(*) FROM weekly_results"), [(1,)])
        self.prices = self.closes
        self.open().step()
        self.assertEqual(self.rows("SELECT count(*) FROM weekly_results"), [(1,)])
