import unittest

from market_replay import opening_prints as op


START = 1000
ITEM = {"start": START, "pair": "SOLUSD", "requested": "20", "prior_close": "9",
        "prior_fill": "2", "bar": ["10", "11", "9", "10.5", "1000", 5]}
TRADES = [
    ["10", "10", "1010.1", "s", "m", "", 38],
    ["11", "100", "1020", "b", "m", "", 40],
    ["9", "200", "1059.9999", "b", "l", "", 41],
    ["10", "90", "1060", "b", "m", "", 42],
    ["10.5", "600", "1290", "s", "l", "", 44],
    ["12", "3", "1300", "b", "l", "", 47],
]


class FirstPrintCoverage(unittest.TestCase):
    def tape(self, rows=TRADES):
        return op.capture_window(ITEM, get=lambda pair, cursor: (rows, cursor + 1, "abc"))

    def test_observed_capacity_and_minute_excludes_late_or_expensive(self):
        result = op.metrics(ITEM, self.tape())
        self.assertEqual(result["first_delay_s"], "10.1")
        self.assertEqual(result["minute_units_at_or_below_open"], "210")
        self.assertEqual(result["minute_buy_aggressor_units_at_or_below_open"], "200")
        self.assertEqual(result["supported_qty"], {"bar": "5", "first": "0.05",
                                                   "minute": "1.05", "first_all": "10"})

    def test_epochs_and_candle_mismatch_never_scored(self):
        for field, value in ((0, "9"), (1, "12"), (2, "8"), (3, "11"), (4, "1200"), (5, 6)):
            bar = ITEM["bar"].copy()
            bar[field] = value
            with self.assertRaisesRegex(ValueError, "inconciliables"):
                op.metrics({**ITEM, "bar": bar}, self.tape())
        tape = self.tape()
        tape["first_after"][0] = "1299.99"
        with self.assertRaisesRegex(ValueError, "testigo"):
            op.metrics(ITEM, tape)

    def test_two_pages_deduplicate_the_boundary_and_require_witness(self):
        todo = iter([TRADES[:3], TRADES[2:]])
        source = lambda pair, cursor: (next(todo), cursor + 1, "abc")
        t = op.capture_window(ITEM, source, pause=lambda s: None)
        self.assertEqual(t["trades"], self.tape()["trades"])
        self.assertEqual(len(t["pages"]), 2)
        todo = iter([TRADES[:2], TRADES[2:4]])
        with self.assertRaisesRegex(ValueError, "Dos páginas"):
            op.capture_window(ITEM, source, pause=lambda s: None)

    def test_unavailable_kept_in_demand_and_old_fill(self):
        missing = {**ITEM, "start": 4000, "bar": None, "requested": "10"}
        blob = {"weeks": {"week": {"total_requests": 2, "selected": [ITEM, missing]}},
                "source": op.URL, "candle_archive_sha256": op.ref.ARCHIVE_HASH,
                "tape": {"SOLUSD/1000": self.tape()}}
        r = op.study(blob)
        self.assertEqual((r["selected"], r["reconciled"]), (2, 1))
        self.assertEqual(r["usd_at_prior_close"]["demand"], 270)
        self.assertEqual(r["usd_at_prior_close"]["old_fill"], 36)
        self.assertEqual(r["uncovered_demand_usd"], 90)
        self.assertEqual(r["old_fills_exceed_first_cap"], 1)

    def test_zero_trade_bar_has_zero_support_and_late_print_can_open_bar(self):
        no_trade = {**ITEM, "bar": ["10", "10", "10", "10", "0", 0]}
        r = op.metrics(no_trade, self.tape(TRADES[-1:]))
        self.assertIsNone(r["first_delay_s"])
        self.assertEqual(r["supported_qty"]["minute"], "0")
        late = {**ITEM, "bar": ["10.5", "10.5", "10.5", "10.5", "600", 1]}
        r = op.metrics(late, self.tape(TRADES[-2:]))
        self.assertEqual(r["first_delay_s"], "290")
        self.assertEqual(r["supported_qty"]["minute"], "0")
        self.assertEqual(r["supported_qty"]["first"], "3")
