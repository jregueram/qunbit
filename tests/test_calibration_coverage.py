import json
import sqlite3
import tempfile
import unittest
from copy import deepcopy
from decimal import Decimal as D
from pathlib import Path

from market_replay import calibration_coverage as coverage
from paper_trading.entry_calibration import PAIRS_SCHEMA, SCHEMA
from paper_trading.market_orders import converted
from paper_trading.v2_market import SCALE, Book
from paper_trading.v2_sizing import reserved_fee_cents


class Coverage(unittest.TestCase):
    proposed = coverage.CUTOFF - 4000
    block = int(proposed // 900) * 900
    published = proposed + 2000

    def row(self, symbol, *, pnl=-100):
        return {
            "market": "place:" + symbol,
            "instrument": symbol,
            "proposed": self.proposed,
            "due": self.proposed + 900,
            "units": SCALE,
            "capital": 10000,
            "reason": None,
            "entry": {"market_key": "place:" + symbol, "quote": "CHF"},
            "exit_at": self.proposed + 905 if pnl is not None else None,
            "pnl": pnl,
            "exit": None,
            "facts": {"bbo_available": True},
        }

    def policy(self, instruments, priced, mean, *, verified=0, reserve=0, booked=None):
        return {
            "block": self.block,
            "published_at": self.published,
            "instruments": instruments,
            "priced": priced,
            "qualified": priced >= 2 and priced * 3 >= instruments * 2,
            "priced_with_fee_reserve": reserve,
            "verified_under_current_costs": verified,
            "mean_net_bps": mean,
            "mean_booked_bps": mean if booked is None else booked,
            "positive_run": 0,
            "negative_run": 0,
            "overlap": False,
        }

    def test_partial_coverage_implied_break_even_excludes_unfilled_entries(self):
        known, missed, unfilled = (
            self.row("A"),
            self.row("B", pnl=None),
            self.row("C", pnl=None),
        )
        unfilled.update(capital=None, reason="minimo_entrada")
        unfilled["facts"]["bbo_available"] = False
        out = coverage.summarize(
            self.block,
            self.published,
            self.policy(3, 1, -100),
            [known, missed, unfilled],
        )
        self.assertEqual(out["mean_missing_to_break_even_bps"], 100)
        self.assertEqual(out["entry_infeasible"], {"minimo_entrada": 1})
        self.assertEqual(out["missing_exits"], {"sin_libro_en_plazo": 1})
        self.assertFalse(out["qualified"])
        self.assertIsNone(out["upper_all_executable_entries_mean_bps"])
        with self.assertRaises(ValueError):
            coverage.summarize(
                self.block,
                self.published,
                self.policy(3, 1, -99),
                [known, missed, unfilled],
            )

    def test_current_fees_coverage_and_independence_require_distinct_conditions(self):
        a, b = self.row("A", pnl=100), self.row("B", pnl=200)
        for r in (a, b):
            r["facts"]["cost_evidence"] = coverage.COST_EVIDENCE
            r["exit"] = {"reserved_capital_cents": 10000, "reserved_pnl_cents": 50}
        policy = self.policy(2, 2, 50, verified=2, reserve=2, booked=150)
        complete = coverage.summarize(self.block, self.published, policy, [a, b])
        self.assertTrue(complete["positive_independent_evidence"])
        self.assertIsNone(complete["mean_missing_to_break_even_bps"])
        policy["overlap"] = True
        self.assertFalse(
            coverage.summarize(self.block, self.published, policy, [a, b])[
                "positive_independent_evidence"
            ]
        )
        a["facts"]["cost_evidence"] = "legacy"
        policy["verified_under_current_costs"] = 1
        self.assertFalse(
            coverage.summarize(self.block, self.published, policy, [a, b])[
                "fee_coverage_eligible"
            ]
        )

    def test_conditional_bid_ceiling_dominates_all_smaller_gross_after_rounded_fees(
        self,
    ):
        r = self.row("A", pnl=None)
        at = r["due"] + 5
        native = Book(D(10), D(11), D(".01"), D(1), at, at, at)
        fx = Book(D(".8"), D(".9"), D(100), D(100), at, at, at)
        r.update(reason="profundidad_salida", exit_at=at, units=10 * SCALE)
        r["entry"]["quote"] = "USD"
        r["facts"].update(
            legs=2,
            fee_rate=str(coverage.FEE),
            min_fee_cents=5,
            slippage=str(coverage.SLIPPAGE),
            entry_gross_cents=9990,
            entry_fee_cents=10,
            cost_schedule={"per_side_bps": [20, 20]},
            reserved_entry_fee_cents=reserved_fee_cents(9990, [20, 20]),
        )
        r["exit"] = {
            "captured_at": at,
            "market_key": r["market"],
            "quote": "USD",
            "bbo_available": False,
            "first_received": at,
            "book": converted(native, fx).record(),
            "native_book": native.record(),
            "fx_book": fx.record(),
            "fx_order": {
                "market_key": "kraken:USDCHF",
                "side": "sell",
                "fx_touch": ".8",
            },
            "gross_cents": 7992,
        }
        top, why = coverage.bid_ceiling(r)
        self.assertIsNone(why)
        committed = 9990 + reserved_fee_cents(9990, [20, 20])
        greatest = max(g - reserved_fee_cents(g, [20, 20]) for g in range(7993))
        self.assertGreaterEqual(top, coverage.bps(greatest - committed, committed))
        self.assertLessEqual(top, coverage.bps(greatest + 2 - committed, committed))
        fake = deepcopy(r)
        fake["exit"]["fx_order"]["market_key"] = "kraken:EURCHF"
        self.assertIsNone(coverage.bid_ceiling(fake)[0])
        r["exit"]["fx_book"]["received_at"] = r["due"] - 1
        self.assertIsNone(coverage.bid_ceiling(r)[0])

    def test_loader_excludes_future_exits_blocks_and_nonrepresentatives(self):
        rows = [self.row("A"), self.row("B", pnl=None)]
        p = self.policy(2, 1, -100)
        p["last_window_end"] = self.proposed + 900 + coverage.EXIT_GRACE
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "study.sqlite3"
            db = sqlite3.connect(path)
            with db:
                db.executescript(
                    PAIRS_SCHEMA.format(table="entry_probes", index="probe") + SCHEMA
                )
                db.execute(
                    "INSERT INTO entry_blocks VALUES(?,?,?)",
                    (self.block, self.published, json.dumps(p)),
                )
                db.execute(
                    "INSERT INTO entry_blocks VALUES(?,?,?)",
                    (self.block + 900, coverage.CUTOFF, "unreadable"),
                )
                for i, r in enumerate(rows):
                    db.execute(
                        """INSERT INTO entry_probes
                        (signal,market,instrument,block,proposed,due,units,representative,entry,facts,capital,reason,exit_at,exit,pnl)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            str(i),
                            r["market"],
                            r["instrument"],
                            self.block,
                            r["proposed"],
                            r["due"],
                            r["units"],
                            1,
                            json.dumps(r["entry"]),
                            json.dumps(r["facts"]),
                            r["capital"],
                            None if i == 0 else "profundidad_salida",
                            r["exit_at"] if i == 0 else coverage.CUTOFF + 1,
                            None if i == 0 else "unreadable",
                            r["pnl"] if i == 0 else 99999,
                        ),
                    )
                db.execute(
                    """INSERT INTO entry_probes(signal,market,instrument,block,proposed,due,units,
                    representative,entry,facts) VALUES('repeat','x','A',?,?,?,1,0,'unreadable','unreadable')""",
                    (self.block, self.proposed, self.proposed + 900),
                )
            db.close()
            result = coverage.study(path)
            self.assertEqual(result["published_blocks"], 1)
            self.assertEqual(
                result["blocks"][0]["missing_exits"], {"sin_libro_en_plazo": 1}
            )
            self.assertEqual(result["priced"], 1)
