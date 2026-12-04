import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from engines.execution.router import Contract, Offer, rank
from market_replay.book import books
from shadow_trading.study import Intent, demo, observe


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.contract = Contract("A", "DEMO", currency="EUR")
        self.q = Offer(
            "A",
            self.contract,
            self.at,
            999,
            1001,
            20,
            fx_chf=Decimal(".95"),
            available_chf_cents=5000,
        )
        self.intent = Intent("intent", self.at, self.contract, "buy", 1)

    def test_comparison_in_chf_after_fees(self):
        costly = replace(self.q, broker="B", ask_cents=1000, commission_chf_cents=20)
        result = rank(
            self.contract, [self.q, costly], side="buy", quantity=2, at=self.at
        )
        self.assertEqual(result["chosen"], "A")
        self.assertEqual(result["eligible"][0]["signed_cost_chf_cents"], 1902)
        self.assertEqual(
            demo()["observations"]["arrival"]["route"]["chosen"], "Paper B"
        )

    def test_sell_proceeds_and_broker_specific_holdings(self):
        good = replace(self.q, broker="B", bid_cents=1001, owned_quantity=3)
        expensive = replace(
            self.q,
            broker="C",
            bid_cents=1001,
            owned_quantity=10,
            commission_chf_cents=5,
        )
        result = rank(
            self.contract,
            [self.q, good, expensive],
            side="sell",
            quantity=2,
            at=self.at,
        )
        self.assertEqual(result["chosen"], "B")
        self.assertEqual(result["eligible"][0]["signed_cost_chf_cents"], -1901)
        self.assertEqual(result["rejected"], {"A": "position_not_held_at_venue"})

    def test_contract_matching_and_gates(self):
        futures = replace(self.contract, kind="future", expiry="2026-03", multiplier=10)
        expected = replace(futures, expiry="2026-06")
        mismatched = replace(self.q, contract=futures)
        short = replace(self.q, broker="B", contract=expected, depth=1)
        late = replace(short, broker="C", at=self.at - timedelta(seconds=2))
        margin = replace(short, broker="D", depth=10)
        result = rank(
            expected,
            [mismatched, short, late, margin],
            side="buy",
            quantity=2,
            at=self.at,
        )
        self.assertIsNone(result["chosen"])
        self.assertEqual(
            result["rejected"],
            {
                "A": "different_contract",
                "B": "insufficient_size_or_depth",
                "C": "quote_outside_time_window",
                "D": "insufficient_collateral",
            },
        )

    def test_shadow_uses_first_post_latency_observation(self):
        quotes = [
            self.q,
            replace(self.q, at=self.at + timedelta(milliseconds=10), ask_cents=1000),
            replace(self.q, at=self.at + timedelta(milliseconds=50), ask_cents=1050),
            replace(self.q, at=self.at + timedelta(milliseconds=60), ask_cents=999),
        ]
        result = observe(quotes, [self.intent])["intent"]
        self.assertEqual(result["route"]["eligible"][0]["touch_cents"], 1050)
        self.assertEqual(
            observe(quotes[:2], [self.intent])["intent"]["status"], "unobserved"
        )
        self.assertEqual(
            observe([quotes[-1]], [self.intent], max_wait_ms=5)["intent"]["status"],
            "no_observation_before_deadline",
        )

    def test_disordered_duplicate_books_rejected(self):
        with self.assertRaisesRegex(ValueError, "chronological"):
            list(
                books(
                    [self.q, replace(self.q, at=self.at - timedelta(milliseconds=10))]
                )
            )
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            list(books([self.q, self.q]))


if __name__ == "__main__":
    unittest.main()
