import unittest
from datetime import date, timedelta

from strategies.designer import compile_rule, study


def series(prices):
    start = date(2020, 1, 1)
    return [((start + timedelta(days=i)).isoformat(), p) for i, p in enumerate(prices)]


class DesignerTests(unittest.TestCase):
    def test_strict_text_json_grammar(self):
        parsed = compile_rule(
            "Reversión 10; stop 5; trailing 3; objetivo 8; parcial 50"
        )
        self.assertEqual(
            parsed,
            {
                "strategy": "reversion",
                "window": 10,
                "stop_pct": 5,
                "trailing_pct": 3,
                "target_pct": 8,
                "partial_pct": 50,
            },
        )
        self.assertEqual(compile_rule(parsed), parsed)
        for invalid in (
            "ema 5; rentabilidad garantizada",
            "ema 5; __import__('os')",
            "ema 2; stop 5; stop 6",
            {"strategy": "dca", "window": True},
            {"strategy": "ema", "window": 2, "code": "x"},
        ):
            with self.assertRaises(ValueError):
                compile_rule(invalid)

    def test_dca_partial_then_gap_through_trailing(self):
        prices = [1.0] * 61 + [1.0, 1.2, 1.3, 1.24, 0.80, 0.8, 0.8, 0.8, 0.8]
        result = study(
            "dca 60; trailing 3; objetivo 8; parcial 50", rows=series(prices)
        )
        buy, partial, stop = result["trades"]
        self.assertEqual([partial["reason"], stop["reason"]], ["objetivo", "trailing"])
        self.assertAlmostEqual(partial["quantity"], 0.5 * buy["quantity"])
        self.assertAlmostEqual(stop["quantity"], partial["quantity"])
        self.assertAlmostEqual(stop["price"], 0.80 * 0.9996)
        for trade in result["trades"]:
            self.assertLess(trade["signal_date"], trade["day"])

    def test_future_changes_do_not_change_first_block(self):
        history = [1 + (i % 7) * 0.01 for i in range(150)]
        changed = history[:125] + [4.0] * 25
        for strategy in ("momentum", "ema", "reversion", "dca"):
            rule = {"strategy": strategy, "window": 5}
            a, b = [study(rule, rows=series(p)) for p in (history, changed)]
            self.assertEqual(a["folds"][0], b["folds"][0])
            self.assertGreater(a["fills"], 0)
            self.assertLess(a["folds"][0]["known_through"], a["folds"][0]["from"])

    def test_official_entry_point(self):
        result = study("momentum 5")
        self.assertIn("histórico BCE", result["data_kind"])
        self.assertGreater(len(result["folds"]), 1)
        self.assertGreater(result["cost_chf"], 0.0)
