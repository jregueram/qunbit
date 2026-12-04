import unittest
from copy import deepcopy
from datetime import datetime
from unittest.mock import patch

from scripts.kraken_snapshot import KrakenSnapshots, aliases, confirmed


class KrakenSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.iso = "2026-12-03T05:33:49.389013Z"
        self.t = datetime.fromisoformat(self.iso).timestamp()
        self.item = {
            "symbol": "CLOUD/USD",
            "timestamp": self.iso,
            "checksum": 4161353117,
            "asks": [
                {"price": f"1.{i:02}", "qty": f"0.{i + 100:04}"} for i in range(10, 20)
            ],
            "bids": [
                {"price": f"0.{i:02}", "qty": "2.0000"} for i in range(99, 89, -1)
            ],
        }

    def test_exact_decimal_scale_and_crc_are_required_and_auditable(self):
        self.item["asks"].reverse()
        book, receipt = confirmed(self.item, {"CLOUD/USD"}, self.t + 0.3)
        self.assertEqual(receipt["checksum"], 4161353117)
        self.assertEqual(receipt["levels"]["bids"][0], ["0.99", "2.0000"])
        self.assertEqual(book.bid_at, self.t)
        self.assertEqual(book.received_at, self.t + 0.3)
        self.assertTrue(book.current(self.t + 59))
        for field in ("duplicate", "precision", "crc", "partial", "symbol"):
            item = deepcopy(self.item)
            if field == "duplicate":
                item["asks"][0] = item["asks"][1]
            if field == "precision":
                item["bids"][0]["qty"] = "2.00"
            if field == "crc":
                item["checksum"] -= 1
            if field == "partial":
                item["asks"].pop()
            if field == "symbol":
                item["symbol"] = "CLOUD/EUR"
            with self.subTest(field=field), self.assertRaises(ValueError):
                confirmed(item, {"CLOUD/USD"}, self.t + 0.3)

    def test_venue_clock_never_replaced_by_receipt_or_future_cutoff(self):
        book, _ = confirmed(self.item, {"CLOUD/USD"}, self.t - 0.3)
        self.assertFalse(book.current(self.t - 0.1))
        self.assertTrue(book.current(self.t + 0.1))
        self.assertFalse(book.current(self.t + 61))
        for received in (self.t - 1.1, self.t + 60.1):
            with self.subTest(received=received), self.assertRaises(ValueError):
                confirmed(self.item, {"CLOUD/USD"}, received)
        self.item["timestamp"] = None
        with self.assertRaises(ValueError):
            confirmed(self.item, {"CLOUD/USD"}, self.t)

    def test_alias_must_resolve_via_exchange_and_ambiguous_pairs_are_rejected(self):
        rows = {
            "XXBTZCHF": {"altname": "XBTCHF", "wsname": "XBT/CHF", "status": "online"},
            "XDGUSD": {"altname": "XDGUSD", "wsname": "XDG/USD", "status": "online"},
            "OLD": {"altname": "DEAD", "wsname": "NO/USD", "status": "cancel_only"},
        }
        self.assertEqual(
            aliases(rows, {"XXBTZCHF", "XBTCHF", "XDGUSD", "DEAD", "CLOUDUSD"}),
            {"XXBTZCHF": "BTC/CHF", "XBTCHF": "BTC/CHF", "XDGUSD": "DOGE/USD"},
        )
        rows["FORK"] = {"altname": "XBTCHF", "wsname": "BTC/USD", "status": "online"}
        with self.assertRaises(ValueError):
            aliases(rows, {"XBTCHF"})
        with patch(
            "paper_trading.valuation_kraken.connect", side_effect=AssertionError("red")
        ):
            self.assertEqual(KrakenSnapshots()(set()), {})
