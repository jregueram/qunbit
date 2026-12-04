import concurrent.futures
import tempfile
import threading
import unittest
from pathlib import Path

from backend.market_sources import URLS, lot_rules
from backend.markets import MarketUniverse


class PublicBatchFixture:
    def __init__(self):
        self.t = 1800000000
        self.price = 100
        self.failed = set()
        self.barrier = threading.Barrier(3)

    def __call__(self, url):
        venue, idx = next((v, ep.index(url)) for v, ep in URLS.items() if url in ep)
        if idx == 0:
            self.barrier.wait(2)
        if venue in self.failed:
            raise OSError("sin conexión")
        if venue == "kraken":
            result = {
                "XDOG": (
                    {"status": "online", "wsname": "XDG/USD", "altname": "XDGUSD"}
                    if idx == 0
                    else {
                        "a": [str(self.price + 0.01), "10", "10"],
                        "b": [str(self.price), "5", "5"],
                        "c": [str(self.price), "1"],
                        "v": ["10", "6000"],
                        "p": ["110", "100"],
                    }
                )
            }
            d = {"result": result, "error": []}
        elif venue == "gate":
            names = ["DOGE"] + [f"COIN{i}" for i in range(1200)]
            d = [
                dict(
                    id=a + "_USDT",
                    base=a,
                    quote="USDT",
                    type="normal",
                    trade_status="tradable",
                    base_name=a,
                )
                if idx == 0
                else dict(
                    currency_pair=a + "_USDT",
                    lowest_ask=str(self.price + 0.01),
                    highest_bid=str(self.price),
                    last=str(self.price),
                    change_percentage="-12",
                    quote_volume="210500",
                )
                for a in names
            ]
        else:
            d = (
                {
                    "symbols": [
                        dict(
                            symbol="COIN1USDT",
                            baseAsset="COIN1",
                            quoteAsset="USDT",
                            status="1",
                            tradeSideType=1,
                            isSpotTradingAllowed=True,
                        )
                    ]
                }
                if idx == 0
                else [
                    dict(
                        symbol="COIN1USDT",
                        bidPrice="1",
                        askPrice="1.1",
                        lastPrice="1",
                        openPrice=".8",
                        bidQty="3",
                        askQty="10",
                        quoteVolume="95000",
                    )
                ]
            )
        return d, self.t - 0.5, self.t, 1000


class Universe(unittest.TestCase):
    def test_native_lot_minimum_and_step_are_separate(self):
        self.assertEqual(
            lot_rules(
                "kraken", {"lot_decimals": 5, "ordermin": "0.02", "costmin": "2"}
            ),
            {"quantity_step": "0.00001", "min_quantity": "0.02", "min_quote": "2"},
        )
        self.assertEqual(
            lot_rules("gate", {"amount_precision": 0, "min_quote_amount": "5"}),
            {"quantity_step": "1", "min_quantity": None, "min_quote": "5"},
        )
        self.assertEqual(
            lot_rules(
                "mexc",
                {
                    "baseSizePrecision": ".001",
                    "quoteAmountPrecisionMarket": "1",
                    "filters": [],
                },
            ),
            {"quantity_step": None, "min_quantity": ".001", "min_quote": "1"},
        )

    def test_mexc_quantity_precision_and_minimum_for_mat_and_cph(self):
        rule = {
            "baseAssetPrecision": 2,
            "quoteAmountPrecisionMarket": "1",
            "filters": [
                {"filterType": "PERCENT_PRICE_BY_SIDE", "bidMultiplierUp": "0.2"}
            ],
        }
        for raw, expected in [("0", "0.01"), ("0.001", "0.001"), (None, None)]:
            with self.subTest(raw=raw):
                self.assertEqual(
                    lot_rules("mexc", {**rule, "baseSizePrecision": raw}),
                    {
                        "quantity_step": "0.01",
                        "min_quantity": expected,
                        "min_quote": "1",
                    },
                )
        explicit = [
            {"filterType": "LOT_SIZE", "stepSize": "0.1", "minQty": "3"},
            {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.25", "minQty": "0.5"},
        ]
        self.assertEqual(
            lot_rules("mexc", {**rule, "filters": explicit}),
            {"quantity_step": "0.25", "min_quantity": "0.5", "min_quote": "1"},
        )

    def test_bulk_dedup_cost_causality_expiry_recovery(self):
        f = PublicBatchFixture()
        with tempfile.TemporaryDirectory() as d:
            u = MarketUniverse(Path(d), transport=f, clock=lambda: f.t)
            u.refresh()
            p = u.query()
            self.assertEqual(p["distinct"], 1201)
            self.assertEqual(p["by_status"], {"warmup": 1201})
            self.assertEqual(
                u.query(text="doge")["rows"][0]["market_key"], "kraken:XDOG"
            )
            self.assertEqual(
                u.query(text="gate:DOGE_USDT")["rows"][0]["market_key"],
                "gate:DOGE_USDT",
            )
            self.assertEqual(
                u.query(text="mexc:COIN1USDT")["rows"][0]["change_24h_pct"], 25
            )
            self.assertIsNone(u.lookup("gate:COIN1_USDT")["bid_size"])
            self.assertEqual(u.shortlist(f.t), [])
            f.t += 30
            f.price = 103
            u.refresh()
            report = u.query()
            self.assertEqual(report["total_evaluations"], 2402)
            self.assertEqual(u.query(view="products")["matches"], 1203)
            self.assertEqual(u.query(view="products", text="DOGE")["matches"], 2)
            self.assertEqual(len(u.query(view="products", page=35)["rows"]), 13)
            self.assertEqual(report["rate"]["compared_products"], 1203)
            self.assertEqual(report["rate"]["per_elapsed_s"], round(1201 / 30, 2))
            pick = u.shortlist(f.t, 1)[0]
            self.assertGreater(pick["score_bps"], 0)
            self.assertIsNone(pick["veto"])
            self.assertEqual(len(u.query(page=2)["rows"]), 35)
            raw = u.lookup("gate:COIN1_USDT")
            self.assertEqual(raw["change_24h_pct"], -12)
            self.assertAlmostEqual(
                raw["score_bps"],
                10000 * (103 / 100.01 * (0.9995 * 0.999 / (1.0005 * 1.001)) ** 2 - 1),
            )
            f.t += 120
            f.failed.update(URLS)
            u.refresh()
            self.assertEqual(u.shortlist(f.t), [])
            self.assertFalse(u.lookup("gate:COIN1_USDT")["manual_available"])
            self.assertEqual(u.query()["by_status"], {"stale": 1201})
            restored = MarketUniverse(Path(d), transport=f, clock=lambda: f.t)
            self.assertEqual(restored.query()["distinct"], 1201)
            self.assertEqual(restored.query()["total_evaluations"], 2402)
            self.assertEqual(restored.shortlist(f.t), [])

    def test_readers_do_not_wait_for_network(self):
        with tempfile.TemporaryDirectory() as d:
            past = threading.Event()
            release = threading.Event()

            def slow(url):
                past.set()
                release.wait(3)
                raise OSError("fin")

            u = MarketUniverse(Path(d), transport=slow)
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                work = pool.submit(u.refresh)
                self.assertTrue(past.wait(2))
                try:
                    self.assertEqual(
                        pool.submit(u.query).result(timeout=1)["distinct"], 0
                    )
                finally:
                    release.set()
                work.result(timeout=2)

    def test_alternate_venue_after_its_own_causal_observations(self):
        feed = PublicBatchFixture()
        with tempfile.TemporaryDirectory() as d:
            u = MarketUniverse(d, transport=feed, clock=lambda: feed.t)
            u.refresh()
            feed.failed.add("kraken")
            for step in (1, 2, 3, 4):
                feed.t += 30
                feed.price += 1
                u.refresh()
                doge = u.query(text="doge")["rows"][0]
                self.assertEqual(
                    (doge["market_key"], doge["status"]),
                    ("gate:DOGE_USDT", "candidate"),
                )
                self.assertAlmostEqual(
                    doge["score_bps"],
                    10000
                    * (
                        feed.price
                        / (feed.price - 0.99)
                        * (0.9995 * 0.999 / (1.0005 * 1.001)) ** 2
                        - 1
                    ),
                )
            self.assertEqual(u.lookup("kraken:XDOG")["status"], "stale")

    def test_equity_with_book_timestamps_and_indicative_daily_reference(self):
        f = PublicBatchFixture()
        quote_stamp = f.t
        price = 10

        def cross(now):
            return [
                dict(
                    market_key="alpaca_iex:TEST",
                    market_id="TEST",
                    venue="alpaca_iex",
                    base="TEST",
                    name="Test",
                    quote="USD",
                    asset_class="equity",
                    bid=price,
                    ask=price + 0.01,
                    bid_size=120,
                    ask_size=150,
                    quote_volume_24h=None,
                    expires_at=now + 65,
                    status="observed",
                    manual_available=True,
                    received_at=now,
                    source_at=quote_stamp,
                ),
                dict(
                    market_key="twse:1234",
                    market_id="1234",
                    venue="twse",
                    base="1234",
                    name="Test stock",
                    quote="TWD",
                    asset_class="equity",
                    last=65,
                    bid=None,
                    ask=None,
                    status="reference",
                    manual_available=False,
                    source_at=now - 86400,
                    received_at=now,
                    source_date="2026-01-03",
                    expires_at=now + 300,
                    comparison_horizon="daily_close",
                    session_change_pct=2,
                ),
            ]

        with tempfile.TemporaryDirectory() as d:
            u = MarketUniverse(d, transport=f, clock=lambda: f.t, cross=cross)
            u.refresh()
            f.t += 30
            price = 11
            u.refresh()
            self.assertIsNone(u.lookup("alpaca_iex:TEST")["score_bps"])
            quote_stamp = f.t + 20
            f.t += 30
            u.refresh()
            self.assertEqual(u.lookup("alpaca_iex:TEST")["research_signal"], "buy")
            self.assertEqual(u.summary()["daily_compared"], 1)
            self.assertEqual(u.lookup("twse:1234")["status"], "reference")
            f.t += 30
            quote_stamp = f.t
            price = 9
            u.refresh()
            self.assertEqual(u.lookup("alpaca_iex:TEST")["research_signal"], "sell")
