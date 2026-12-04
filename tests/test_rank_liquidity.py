import unittest
from copy import deepcopy
from decimal import Decimal

from market_replay.rank_forward import adjudicate, exit_liquidity
from tests.test_rank_forward import event, product


class ExitLiquidity(unittest.TestCase):
    def setUp(self):
        self.fx = product("USD")
        self.first = product("ONE", "USD", "gate")
        self.second = product("TWO", "USD", "mexc")
        self.plan = {
            "selection": [self.first, self.second],
            "control_and_fx": {"USD": self.fx},
        }
        self.entries = {
            key: {"status": "valued", "units": "60", "cash_residual_chf": "0"}
            for key in ("rank1", "rank2")
        }
        self.book = event([self.first, self.second, self.fx], 106, price=1)
        for source in self.book["sources"].values():
            source["rules"]["fee_bps"] = "0"
        self.book["sources"][self.fx["market_key"]]["book"]["bid_size"] = "100"

    def test_exact_common_conversion_and_two_reads_do_not_duplicate_depth(self):
        samples = [self.book, deepcopy(self.book)]
        samples[1]["observed_at"] = 110
        out = exit_liquidity(self.plan, self.entries, samples, 100)
        self.assertEqual(set(out), {"rank2"})
        detail = out["rank2"]
        self.assertEqual(detail["selected_market_key"], self.second["market_key"])
        self.assertEqual(detail["depth_market_key"], self.fx["market_key"])
        self.assertEqual(
            (detail["book_side"], detail["quantity_currency"]), ("bid", "USD")
        )
        self.assertEqual(detail["attempt"], 2)
        self.assertEqual(detail["observed_utc"], "1970-01-01T00:01:50+00:00")
        self.assertTrue(detail["leg_sufficient_in_isolation"])
        self.assertEqual(Decimal(detail["offered_units"]), Decimal("100"))
        # 60 native units at 1 USD, minus five basis points before conversion.
        self.assertEqual(Decimal(detail["previously_consumed_units"]), Decimal("59.970"))
        self.assertEqual(Decimal(detail["required_units"]), Decimal("59.970"))
        self.assertEqual(Decimal(detail["remaining_units"]), Decimal("40.030"))
        historical = adjudicate(self.plan, "exit", samples, 100, self.entries)
        self.assertEqual(
            historical["rank2"],
            {"status": "missing", "reason": "profundidad:kraken:USDCHF"},
        )
        self.assertEqual(exit_liquidity(self.plan, self.entries, samples, 100, historical), out)
        historical["rank1"]["cash_chf"] = "0.01"
        self.assertEqual(exit_liquidity(self.plan, self.entries, samples, 100, historical), {})

    def test_native_level_alone_too_small_and_portfolios_are_independent(self):
        native = product("BTC")
        plan = {"selection": [native], "control_and_fx": {"BTC": native}}
        entries = {
            "rank1": dict(self.entries["rank1"]),
            "btc": dict(self.entries["rank1"], units="120"),
        }
        quotes = [event([native], 106, price=1, depth=100)]
        detail = exit_liquidity(plan, entries, quotes, 100)
        self.assertEqual(set(detail), {"btc"})
        self.assertEqual(detail["btc"]["quantity_currency"], "BTC")
        self.assertEqual(detail["btc"]["previously_consumed_units"], "0")
        self.assertFalse(detail["btc"]["leg_sufficient_in_isolation"])

    def test_final_cause_replaces_prior_depth_and_a_completed_exit_is_omitted(self):
        for final_depth in ("200", None):
            with self.subTest(final_depth=final_depth):
                last = deepcopy(self.book)
                if final_depth is None:
                    del last["sources"][self.fx["market_key"]]
                else:
                    last["sources"][self.fx["market_key"]]["book"]["bid_size"] = (
                        final_depth
                    )
                self.assertEqual(
                    exit_liquidity(self.plan, self.entries, [self.book, last], 100),
                    {},
                )
        self.assertEqual(exit_liquidity(self.plan, self.entries, [], 100), {})
