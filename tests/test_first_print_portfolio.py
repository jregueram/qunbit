import unittest
from copy import deepcopy
from decimal import Decimal

from market_replay import first_print_portfolio as replay
from market_replay.cost_guard_study import SCENARIOS, Wallet
from paper_trading.v2_market import SCALE


class FirstPrintPortfolioTests(unittest.TestCase):
    def setUp(self):
        self.bar = [300, "10", "12", "8", "11", None, "2000", 8]
        self.record = {
            "pair": "SOLUSD",
            "since": 299 * 10**9,
            "response_sha256": "0" * 64,
            "prefix": [["299.2", "9", "100", 1], ["301.51", "10", "40", 2]],
        }

    def test_only_first_trade_affects_size_on_both_sides(self):
        lookup = replay.FirstPrints({"SOLUSD-300": self.record})
        self.assertEqual(lookup("SOL", self.bar), 40)
        wallet = Wallet()
        cost = SCENARIOS["paper_10bp"]
        rows = {"SOL": self.bar}
        marks = {"SOL": Decimal(10)}
        for side in ("buy", "sell"):
            wallet.settle(
                {
                    "SOL": {
                        "side": side,
                        "qty": SCALE,
                        "depth": Decimal(12),
                        "from_close": 300,
                    }
                },
                rows,
                marks,
                300,
                cost,
                fill_participation=Decimal(".005"),
                participation_volume=lookup,
            )
        self.assertEqual([item[3] for item in wallet.fills], [SCALE // 5] * 2)
        self.assertEqual(wallet.units["SOL"], 0)
        self.assertLess(wallet.cash, replay.ref.harness.INITIAL)

    def test_missing_conflicting_or_late_record_fails_closed(self):
        for key, value in (("pair", "XXBTZUSD"), ("since", 0), ("prefix", [])):
            with self.subTest(key=key), self.assertRaises(ValueError):
                replay.first_quantity(
                    dict(self.record, **{key: value}), "SOLUSD", self.bar
                )
        for index, value in ((0, "299.7"), (0, "600"), (1, "11"), (2, "2001"), (3, 5)):
            record = deepcopy(self.record)
            record["prefix"][-1][index] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                replay.first_quantity(record, "SOLUSD", self.bar)
        with self.assertRaises(ValueError):
            replay.FirstPrints({})("SOL", self.bar)
