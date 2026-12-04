from copy import deepcopy
from decimal import Decimal as D
import gzip
import json
import unittest

from market_replay import cross_venue as cv


class CrossVenue(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw=json.loads(gzip.decompress(cv.IN.read_bytes()))
        cls.rules=cv.metadata(cls.raw["catalogues"])

    def test_instrument_substitution_checksum_and_invalid_time_are_rejected(self):
        batch=deepcopy(self.raw["rounds"][0])
        a,b="mexc:BTC","mexc:ETH"
        batch["rest"][a],batch["rest"][b]=batch["rest"][b],batch["rest"][a]
        with self.assertRaisesRegex(ValueError,"identity"):
            cv.read_books(batch,self.rules)
        batch=deepcopy(self.raw["rounds"][0])
        batch["kraken"]["XBTUSDT"]["checksum"] ^= 1
        with self.assertRaisesRegex(ValueError,"checksum"):
            cv.read_books(batch,self.rules)
        fixed=cv.read_books(self.raw["rounds"][0],self.rules)
        self.assertEqual(cv.timing({"start":0,"end":batch["end"]+10},[fixed[a],fixed[b]]),"stale_or_future")

    def test_archive_has_all_directions_without_looking_ahead_for_size(self):
        report=cv.replay(self.raw)
        self.assertEqual(len(report["routes"]),12)
        for row in report["routes"].values():
            first,second=row["rounds"]
            if first.get("fixed_units") is not None and second.get("fixed_units") is not None:
                self.assertEqual(first["fixed_units"],second["fixed_units"])
            if any(r["status"]!="evaluated" for r in row["rounds"]):
                self.assertFalse(row["positive_twice"])
            for r in (first,second):
                if r["status"]=="evaluated":
                    self.assertLessEqual(D(r["fx_budget_chf"]),100)
                    self.assertGreaterEqual(D(r["published_fee_upper_bound_zero_slip_bps"]),D(r["net_bps"]))

    def test_positive_first_cross_can_lose_after_restoring_venue_inventory(self):
        def book(bid,ask):
            return cv.Book(D(bid),D(ask),D(10000),D(10000),10,10,10)
        rules={k:{"quantity_step":"0.001","min_quantity":"0.001","min_quote":"0.001",
                  "published_bps":"5","fee_bps":"5"} for k in ("gate:BTC","mexc:BTC","kraken:FX")}
        books={"gate:BTC":book("9.99","10.0"),"mexc:BTC":book("10.2","10.21"),"kraken:FX":book(".89",".90")}
        trade=cv.route({"start":9,"end":10},books,rules,"BTC","gate","mexc")
        self.assertEqual(trade["status"],"evaluated")
        self.assertGreater(D(trade["net_usdt"]),0)
        reverse=cv.restore(books,rules,"BTC","gate","mexc",D(trade["fixed_units"]))
        self.assertLess(D(trade["net_usdt"])+reverse,0)
