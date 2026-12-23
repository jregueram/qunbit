from decimal import Decimal as D
import unittest
from paper_trading.native_quote_route import Book, Leg, route, wallet_usd, usd_value, UnusableQuote
NOW=10000.0
def book(bid="9.9",ask="10.1",size="100",age=1,received_age=0):
    return Book(D(bid),D(ask),D(size),D(size),NOW-age,NOW-age,NOW-received_age)
def leg(quote="USDT",b=None):
    return Leg("fixture:BTC"+quote,"BTC",quote,b or book())
def cross(b=None):
    return Leg("fixture:USDTUSD","USDT","USD",b or book(".98",".99","10"))
class NativeRoutes(unittest.TestCase):
    def test_direct_usd_no_fx(self):
        r=route(leg("USD"),"USD",NOW)
        self.assertEqual(r.legs,1)
        self.assertIsNone(r.fx)
        self.assertEqual(r.book.ask,D("10.1"))
    def test_direct_usdt_no_fx(self):
        r=route(leg(),"USDT",NOW)
        self.assertEqual(r.legs,1)
        self.assertIsNone(r.fx)
    def test_direct_ignores_irrelevant_stale_fx(self):
        self.assertEqual(route(leg(),"USDT",NOW,cross(book(age=100))).legs,1)
    def test_usdt_to_usd_bid_ask(self):
        r=route(leg(),"USD",NOW,cross())
        self.assertEqual(r.legs,2)
        self.assertEqual(r.book.bid,D("9.9")*D(".98"))
        self.assertEqual(r.book.ask,D("10.1")*D(".99"))
        self.assertLess(r.book.ask_size,D("2"))
    def test_usd_to_usdt_bid_ask(self):
        r=route(leg("USD"),"USDT",NOW,cross())
        self.assertAlmostEqual(r.book.bid,D("9.9")/D(".99"))
        self.assertAlmostEqual(r.book.ask,D("10.1")/D(".98"))
        self.assertLess(r.book.ask_size,D("2"))
    def test_missing_cross(self):
        with self.assertRaisesRegex(UnusableQuote,"fx:missing_usdt_usd_book"):route(leg(),"USD",NOW)
    def test_stale_native(self):
        with self.assertRaisesRegex(UnusableQuote,"native:stale"):route(leg(b=book(age=61)),"USDT",NOW)
    def test_stale_fx(self):
        with self.assertRaisesRegex(UnusableQuote,"fx:stale"):route(leg(),"USD",NOW,cross(book(age=61)))
    def test_future_native(self):
        with self.assertRaisesRegex(UnusableQuote,"native:future_timestamp"):route(leg(b=book(age=-1.467)),"USDT",NOW)
    def test_future_fx(self):
        with self.assertRaisesRegex(UnusableQuote,"fx:future_timestamp"):route(leg(),"USD",NOW,cross(book(age=-.1)))
    def test_future_receipt(self):
        with self.assertRaisesRegex(UnusableQuote,"native:future_timestamp"):route(leg(b=book(received_age=-1)),"USDT",NOW)
    def test_wrong_cross_identity(self):
        with self.assertRaisesRegex(UnusableQuote,"missing_usdt_usd_book"):
            route(leg(),"USD",NOW,Leg("fixture:USDCUSD","USDC","USD",book(".98",".99")))
    def test_depeg(self):
        self.assertEqual(wallet_usd({"USD":"10","USDT":"100"},NOW,cross()),D("108.5"))
    def test_incomplete_valuation(self):
        with self.assertRaisesRegex(UnusableQuote,"valuation_fx:missing_usdt_usd_book"):
            wallet_usd({"USD":"10","USDT":"100"},NOW)
    def test_no_chf(self):
        with self.assertRaises(ValueError):route(leg("CHF"),"USD",NOW)
        with self.assertRaises(ValueError):route(leg(),"CHF",NOW)
        with self.assertRaises(ValueError):wallet_usd({"CHF":"100"},NOW)
    def test_invalid_cash(self):
        for v in ("-1","NaN","Infinity"):
            with self.assertRaises(ValueError):usd_value(v,"USD",NOW)
    def test_zero_usdt_no_fx_needed(self):
        self.assertEqual(wallet_usd({"USD":"25","USDT":"0"},NOW),D(25))
if __name__=="__main__":unittest.main(verbosity=2)
