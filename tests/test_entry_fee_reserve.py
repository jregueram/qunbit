import unittest
from decimal import Decimal as D

from backend.markets import classify
from paper_trading.entry_fees import catalog_fee, entry_reserve
from paper_trading.v2_market import Book
from paper_trading.v2_opportunities import scan
from paper_trading.v2_sizing import amount, SCALE


class EntryFees(unittest.TestCase):
    def test_native_and_chf_conversion_have_distinct_venue_rates_and_units(self):
        def reserve(v, b, q, fee=None):
            return entry_reserve(dict(venue=v, base=b, quote=q, catalog_fee_bps=fee))

        self.assertEqual([bp for bp, _ in reserve("kraken", "BTC", "USDT")], [80, 20])
        self.assertEqual([bp for bp, _ in reserve("kraken", "EUR", "CHF")], [20])
        self.assertEqual([bp for bp, _ in reserve("kraken", "USDC", "USD")], [20, 20])
        self.assertEqual(catalog_fee("mexc", {"takerCommission": ".0005"}), 5)
        self.assertEqual(catalog_fee("gate", {"fee": ".2"}), 20)
        self.assertEqual(catalog_fee("mexc", {"takerCommission": "nan"}), None)
        self.assertEqual(
            reserve("mexc", "BTC", "USDT", 5)[0], (5, "mexc_public_symbol_taker")
        )
        self.assertEqual(reserve("mexc", "BTC", "USDT")[0][0], 40)
        self.assertTrue(reserve("gate", "BTC", "USDT", 37)[0][1].startswith("stress"))
        self.assertEqual(reserve("gate", "BTC", "USDT", 37)[0][0], 37)

    def test_broad_first_pass_buy_threshold_changes_while_sell_threshold_holds(self):
        r = dict(
            bid=101.0,
            ask=101.01,
            venue="kraken",
            base="ETH",
            quote="CHF",
            market_key="kraken:ETHCHF",
            quote_volume_24h=1000000,
        )
        past = dict(bid=99.99, ask=100, received_at=10, source_at=10)
        old = classify(r, past, 20, 20)
        new = classify(r, past, 20, 20, reserve_entry_fees=True)
        self.assertEqual(old["status"], "candidate")
        self.assertEqual(new["status"], "below_cost")
        self.assertEqual(new["sell_score_bps"], old["sell_score_bps"])
        self.assertEqual(new["manual_available"], old["manual_available"])

    def test_ibm_preview_and_selection_use_reserve_without_changing_paper_or_sells(
        self,
    ):
        book = Book(D("100.299"), D("100.301"), D(9999), D(9999), 100, 100, 100)
        args = dict(
            now=100,
            signal="buy",
            cash_chf=10000,
            equity_chf=10000,
            held_units=0,
            can_buy=True,
        )
        reserve = entry_reserve(dict(venue="kraken", base="BTC", quote="CHF"))
        required = dict(physical_target_pct=-1, proposal_cap_pct=12)
        weak = [99.5] * 32
        self.assertIsNotNone(
            scan("BTC", weak, book, **args, **required)["hardware_candidate"]
        )
        self.assertIsNone(
            scan("BTC", weak, book, **args, **required, cost_reserve=reserve)[
                "hardware_candidate"
            ]
        )
        strong = [97] * 32
        order = scan("BTC", strong, book, **args, cost_reserve=reserve)["selected"]
        preview = scan("BTC", strong, book, **args, **required, cost_reserve=reserve)[
            "hardware_candidate"
        ]
        self.assertAlmostEqual(preview["cost"] * 100, order["roundtrip_cost_pct"])
        self.assertGreater(
            order["roundtrip_cost_pct"], order["paper_roundtrip_cost_pct"]
        )
        self.assertEqual(
            order["fee_chf"],
            amount(book, "buy", int(D(order["quantity"]) * SCALE))[2] / 100,
        )
        args.update(signal="sell", held_units=5)
        self.assertEqual(
            scan("BTC", [103] * 32, book, **args),
            scan("BTC", [103] * 32, book, **args, cost_reserve=reserve),
        )

    def test_fee_reserve_never_relaxes_the_price_jump_guard(self):
        closes = [100 * 1.006**j for j in range(32)]
        p = D(str(closes[-1] * 1.023))
        book = Book(p - D(".001"), p + D(".001"), D(9999), D(9999), 100, 100, 100)
        args = dict(
            now=100,
            signal="buy",
            cash_chf=10000,
            equity_chf=10000,
            held_units=0,
            can_buy=True,
            cost_guard=True,
            confirm_signal_cost=True,
        )
        reserve = entry_reserve(dict(venue="kraken", base="BTC", quote="CHF"))
        for fees in (None, reserve):
            with self.subTest(reserve=fees):
                result = scan("BTC", closes, book, **args, cost_reserve=fees)
                self.assertIsNone(result["selected"])
                self.assertGreater(result["rejected"]["confirmation"], 0)
