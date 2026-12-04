import unittest
from decimal import Decimal

from paper_trading.entry_quality import EntryQuality
from paper_trading.v2_market import Book
from paper_trading.v2_opportunities import scan
from paper_trading.v2_sizing import amount, round_trip_cost, size_order


class CausalCostGuardTests(unittest.TestCase):
    def decision(self, closes, midpoint, *, side="buy", units=0, **options):
        mid = Decimal(str(midpoint))
        book = Book(mid - Decimal(".005"), mid + Decimal(".005"),
                    Decimal(500), Decimal(500), 100, 100, 100)
        return scan("TEST", closes, book, now=100, signal=side, cash_chf=8000,
                    equity_chf=10000, held_units=units, can_buy=True,
                    cost_guard=True, **options)

    def test_incomplete_window_and_intrabar_jump_do_not_open_positions(self):
        for closes, price in [([99, 99.3, 99.6, 99.9, 100], 100),
                              ([99 + i * .1 for i in range(32)], 108)]:
            result = self.decision(closes, price)
            self.assertIsNone(result["selected"])
            self.assertGreater(result["rejected"]["confirmation"], 0)

    def test_confirmed_trend_records_adjusted_edge_and_rounded_costs(self):
        closes = [100 + i for i in range(32)]
        result = self.decision(closes, 131)
        order = result["selected"]
        self.assertEqual(order["side"], "buy")
        self.assertLessEqual(order["target_pct"], order["risk_cap_pct"])
        self.assertLess(order["adjusted_edge_pct"], abs(order["edge_pct"]))
        self.assertGreater(order["adjusted_edge_pct"], 1.25 * order["roundtrip_cost_pct"])
        self.assertGreater(result["rejected"]["volatility_limit"], 0)

    def test_noise_preserves_holdings_until_evidence_requests_reduction(self):
        closes = [100.01] * 32
        args = dict(side="sell", units=10)
        routine = self.decision(closes, 100, **args)
        self.assertIsNone(routine["selected"])
        self.assertGreater(routine["rejected"]["sell_band"], 0)
        risk = self.decision(closes, 100, physical_target_pct=0, **args)
        self.assertEqual(risk["selected"]["side"], "sell")
        self.assertIsNone(self.decision(closes, 100, physical_target_pct=15, **args)["selected"])

    def test_real_down_move_still_closes_inventory(self):
        result = self.decision(list(range(132, 100, -1)), 100, side="sell", units=10)
        self.assertEqual(result["selected"]["side"], "sell")

    def test_sizing_contracts_as_realized_volatility_rises(self):
        volatile = EntryQuality.measure([100, 130, 100, 135, 120, 140], 140)
        calm = EntryQuality.measure([100, 101, 102, 103, 104, 105], 105)
        self.assertLess(volatile.exposure_limit, calm.exposure_limit)

    def test_fx_conversion_is_priced_on_both_legs_and_both_sides(self):
        bid, ask = Decimal("99.995"), Decimal("100.005")
        book = Book(bid, ask, Decimal(500), Decimal(500), 100, 100, 100)
        qty = 100_000_000
        buy, paid, fx_fee = amount(book, "buy", qty, legs=2)
        sell, received, exit_fee = amount(book, "sell", qty, legs=2)
        self.assertEqual(buy, ask * Decimal("1.0005") ** 2)
        self.assertEqual(sell, bid * Decimal(".9995") ** 2)
        self.assertEqual((fx_fee, exit_fee), (22, 20))
        plan = size_order(book, "buy", .04, cash=800000, equity=1000000, held=0, legs=2)
        self.assertGreaterEqual(round_trip_cost(book, "buy", plan, legs=2), .006)
        self.assertGreater(paid + fx_fee, received - exit_fee)
