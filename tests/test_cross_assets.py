import os
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from unittest.mock import patch

from backend import cross_assets as c

AT = datetime(2026, 12, 2, 15, 0, tzinfo=UTC).timestamp()


def iso(offset):
    return datetime.fromtimestamp(AT + offset, UTC).isoformat()


class CrossAssets(unittest.TestCase):
    def setUp(self):
        c._cache.clear()
        self.addCleanup(c._cache.clear)

    def test_equities_require_issuer_membership_and_changes_keep_daily_horizon(self):
        def read(url):
            if url == c.ISSUERS["twse"]:
                return [{"公司代號": "1101", "英文簡稱": "TCC"}], AT
            if url == c.FUNDS:
                return [{"基金代號": "0050", "基金英文名稱": "Taiwan 50 ETF"}], AT
            return [
                {"Code": symbol, "Date": "1151201", "ClosingPrice": "60", "Change": chg}
                for symbol, chg in [
                    ("1101", "+3.00"),
                    ("0050", "--"),
                    ("012345", "0.1"),
                ]
            ], AT

        with patch.object(c, "_read", side_effect=read):
            equity, fund = c._taiwan("twse")
        self.assertEqual(
            (equity["base"], equity["asset_class"], fund["asset_class"]),
            ("1101", "equity", "etf"),
        )
        self.assertEqual(equity["session_reference_price"], 57)
        self.assertAlmostEqual(equity["session_change_pct"], 100 * 3 / 57)
        self.assertEqual(equity["comparison_horizon"], "daily_close")
        self.assertIsNone(equity["change_24h_pct"])
        self.assertFalse(equity["manual_available"])
        self.assertIsNone(fund["session_change_pct"])

    def test_iex_bars_require_contiguous_regular_trade_bars_causal_through_receipt(
        self,
    ):
        now = AT + 10800
        earliest = int(now) - 32 * 300

        def bar(start):
            return {
                "t": datetime.fromtimestamp(start, UTC).isoformat(),
                "v": 5,
                "n": 1,
                "c": 123.5,
            }

        bars = [bar(t) for t in range(earliest, int(now) + 300, 300)]
        clock = {"is_open": True, "timestamp": iso(10800), "next_close": iso(21600)}
        market = {
            "market_key": "alpaca_iex:BND",
            "venue": "alpaca_iex",
            "market_id": "BND",
        }

        def read(url, headers):
            if url == c.ALPACA_CLOCK:
                return clock, now + 1
            if url.startswith(c.ALPACA_CALENDAR):
                return [
                    {"date": "2026-12-02", "open": "09:30", "close": "16:00"}
                ], now + 1
            self.assertIn("feed=iex", url)
            self.assertIn("timeframe=5Min", url)
            return {"bars": bars, "symbol": "BND"}, now + 2

        with (
            patch.object(c, "_alpaca_headers", return_value={"fixture": "test"}),
            patch.object(c, "_read", side_effect=read),
        ):
            result = c.closed_bars(market, now)
            self.assertEqual(len(result), 32)
            self.assertEqual(result[-1], (int(now), 123.5, now + 2))
            self.assertTrue(
                all(result[i][0] + 300 == result[i + 1][0] for i in range(31))
            )
            with patch.dict(bars[2], {"v": 0}):
                self.assertEqual(c.closed_bars(market, now), [])
            bars.pop(3)
            self.assertEqual(c.closed_bars(market, now), [])
            with patch.dict(clock, {"is_open": False}):
                self.assertEqual(c.closed_bars(market, now), [])
        with (
            patch.object(c, "_alpaca_headers", return_value=None),
            patch.object(c, "_read") as read,
        ):
            self.assertEqual(c.closed_bars(market, now), [])
            read.assert_not_called()

    def test_swiss_profile_and_clock_are_preserved_without_tradable_size(self):
        raw = [
            {
                "topo": {"platform": "SwissquoteCapitalMarkets", "server": "Live7"},
                "spreadProfilePrices": [
                    {"spreadProfile": "elite", "bid": 50, "ask": 51},
                    {"spreadProfile": "premium", "bid": 40, "ask": 41},
                ],
                "ts": (AT + 0.5) * 1000,
            }
        ]
        with patch.object(c, "_read", return_value=(raw, AT)):
            (row,) = c._swiss("XAG")
        self.assertEqual(
            (row["source_at"], row["received_at"], row["bid"], row["ask"]),
            (AT + 0.5, AT, 40, 41),
        )
        self.assertFalse(row["manual_available"])
        self.assertEqual(row["status"], "clock_skew")
        self.assertIsNone(row["bid_size"])
        self.assertIsNone(row["last"])
        with self.assertRaises(ValueError):
            c.depth(row)

    def test_cash_bond_auction_is_not_a_bond_fund_or_intraday_depth(self):
        treas = [
            {
                "cusip": "912810UW6",
                "security_type": "Bond",
                "comp_auction_close_date": "2026-10-08",
                "record_date": "2026-10-08",
                "maturity_date": "2056-08-15",
                "high_price": "92.889131",
                "price_per_amt": "100",
            }
        ]
        with patch.object(
            c,
            "_read",
            return_value=({"data": treas + [dict(treas[0], high_price="null")]}, AT),
        ):
            (bond,) = c._treasury()
        with patch.object(
            c,
            "_read",
            return_value=(
                [
                    {
                        "Date": "1151201",
                        "SecuritiesCompanyCode": "00679B",
                        "Close": "26.04",
                        "TransactionAmount": "334919618",
                        "LatestBidPrice": "26.03",
                        "LatesAskPrice": "26.04",
                    }
                ],
                AT,
            ),
        ):
            (fund,) = c._taiwan("tpex")
        self.assertEqual(
            (bond["last"], bond["unit"], bond["source_date"]),
            (92.889131, "100 USD de principal nominal", "2026-10-08"),
        )
        self.assertEqual(
            (bond["asset_class"], fund["asset_class"], fund["quote"]),
            ("direct_bond", "bond_etf", "TWD"),
        )
        for item in (bond, fund):
            self.assertFalse(item["manual_available"])
            self.assertIsNone(item["ask"])
            self.assertIsNone(item["quote_volume_24h"])
            self.assertEqual(item["source_time_precision"], "day")
        self.assertEqual(fund["session_turnover"], 334919618)

    def test_iex_rechecks_clock_venue_depth_and_condition_before_each_fill(self):
        quote = {
            "t": iso(-2),
            "bp": 101.2,
            "ap": 101.3,
            "bs": 12,
            "as": 3,
            "bx": "V",
            "ax": "V",
            "c": ["R"],
        }
        clock = {"is_open": True, "timestamp": iso(-1), "next_close": iso(1800)}

        def fetch(url, headers):
            self.assertEqual(headers["APCA-API-KEY-ID"], "local-example")
            return (
                clock if url == c.ALPACA_CLOCK else {"quotes": {"IEF": quote.copy()}}
            ), AT

        env = {"APCA_API_KEY_ID": "local-example", "APCA_API_SECRET_KEY": "fixture"}
        with (
            TemporaryDirectory() as isolated,
            patch("backend.alpaca_paper99.ROOT", Path(isolated)),
            patch.dict(os.environ, env),
            patch.object(c, "_read", side_effect=fetch) as reader,
            patch.object(c.time, "time", return_value=AT),
        ):
            (row,) = c._alpaca(["IEF"])
            self.assertTrue(row["manual_available"])
            self.assertEqual(row["asset_class"], "bond_etf")
            book = c.depth(row)
            self.assertEqual(
                (book["bid_size"], book["ask_size"], book["ask_at"]), (12, 3, AT - 2)
            )
            self.assertEqual(reader.call_count, 4)
            for key, bad in [
                ("t", iso(-31)),
                ("t", iso(1)),
                ("bs", 0),
                ("as", -1),
                ("bx", "N"),
                ("c", ["H"]),
                ("ap", 100),
            ]:
                with (
                    self.subTest(key=key, bad=bad),
                    patch.dict(quote, {key: bad}),
                    self.assertRaises(ValueError),
                ):
                    c.depth(row)
            clock["is_open"] = False
            with self.assertRaises(ValueError):
                c.depth(row)
            clock.update(is_open=True, next_close=iso(0))
            with self.assertRaises(ValueError):
                c.depth(row)
        with patch.object(c, "_read") as reader, self.assertRaises(ValueError):
            c.depth({**row, "market_id": "not-in-catalog"})
        reader.assert_not_called()

    def test_derivative_top_levels_are_observed_but_cannot_enter_cash_wallet(self):
        env = {
            "QUNBIT_OANDA_PRACTICE_ACCOUNT": "101-001-1234567-001",
            "QUNBIT_OANDA_PRACTICE_TOKEN": "fixture",
        }
        quote = {
            "instrument": "USB10Y_USD",
            "tradeable": True,
            "time": iso(-4),
            "bids": [
                {"price": "109.5", "liquidity": 12},
                {"price": "109.6", "liquidity": 4},
            ],
            "asks": [
                {"price": "109.9", "liquidity": 8},
                {"price": "109.8", "liquidity": 9},
            ],
        }

        def read(url, headers):
            self.assertTrue(
                url.startswith("https://api-fxpractice.oanda.com/v3/accounts/")
            )
            return (
                {"instruments": [{"name": "USB10Y_USD", "type": "CFD"}]}
                if url.endswith("/instruments")
                else {"prices": [quote]}
            ), AT

        with patch.dict(os.environ, env), patch.object(c, "_read", side_effect=read):
            (row,) = c._oanda(c.CFDS)
            self.assertEqual(
                (row["asset_class"], row["bid"], row["ask"], row["ask_size"]),
                ("bond_cfd", 109.6, 109.8, 9),
            )
            self.assertTrue(row["venue_tradeable"])
            self.assertFalse(row["manual_available"])
            with self.assertRaises(ValueError):
                c.depth(row)

    def test_threaded_failure_keeps_original_source_times_and_limits_requests(self):
        sample = [{"source_at": AT, "received_at": AT}]
        with (
            patch.object(c.time, "time", return_value=AT),
            patch.object(c, "_ibm", return_value=sample) as reader,
            ThreadPoolExecutor(5) as pool,
        ):
            copies = list(pool.map(lambda i: c._cached("price", 10, c._ibm), range(5)))
        self.assertEqual(reader.call_count, 1)
        self.assertTrue(all(rows == sample for rows in copies))
        with (
            patch.object(c.time, "time", return_value=AT + 11),
            patch.object(c, "_ibm", side_effect=OSError()) as reader,
        ):
            self.assertEqual(c._cached("price", 10, c._ibm), sample)
            self.assertEqual(c._cached("price", 10, c._ibm), sample)
        self.assertEqual(reader.call_count, 1)
