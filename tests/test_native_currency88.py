import unittest
from decimal import Decimal as D
from paper_trading.v2_market import Book
from paper_trading.native_currency import (
    NativeQuote,FeePolicy,NativeInputError,freshness,settle,apply,
    usd_liquidation_value,expected_net,
)
NOW=1000
def book(bid="1",ask="1.01",at=999,depth="100"):
    return Book(D(bid),D(ask),D(depth),D(depth),at,at,999)
POLICY=FeePolicy(D(".001"),D(".05"),D(".0005"),D(".01"))
def quote(currency="USDT",b=None,venue="mexc"):
    return NativeQuote(venue,"TEST"+currency,"TEST",currency,b or book())
def order(q,side="buy",qty="10"):
    return settle(q,side,D(qty),NOW,POLICY,lot_step=D(".1"),min_quantity=D(".1"),min_notional=D("1"))
class NativeCurrency(unittest.TestCase):
    def test_direct_usd_no_conversion(self):
        f=order(quote("USD"));self.assertEqual(f.currency,"USD");self.assertEqual(f.gross,D("10.11"));self.assertEqual(f.fee,D(".05"))
    def test_direct_usdt_no_fx_and_single_fee(self):
        f=order(quote());c,p=apply({("mexc","USDT"):D(20)}, {}, f)
        self.assertEqual(c[("mexc","USDT")],D("9.84"));self.assertEqual(p[("mexc","TESTUSDT","TEST")],D(10))
    def test_sales_credit_same_currency(self):
        f=order(quote(),"sell");c,p=apply({}, {("mexc","TESTUSDT","TEST"):D(10)},f)
        self.assertEqual(c[("mexc","USDT")],D("9.94"));self.assertEqual(p[("mexc","TESTUSDT","TEST")],0)
    def test_no_cross_venue_or_currency_funding(self):
        for cash in ({("gate","USDT"):100},{("mexc","USD"):100},{("mexc","USDT"):10}):
            with self.assertRaisesRegex(NativeInputError,"native_funds"):apply(cash,{},order(quote()))
    def test_oversell(self):
        with self.assertRaisesRegex(NativeInputError,"insufficient_position"):apply({}, {},order(quote(),"sell"))
    def test_reject_stale(self):
        with self.assertRaisesRegex(NativeInputError,"native_stale"):order(quote(b=book(at=939)))
    def test_reject_future(self):
        with self.assertRaisesRegex(NativeInputError,"future_timestamp"):order(quote(b=book(at=1000.2)))
    def test_reject_missing_receipt(self):
        b=Book(D(1),D(1),D(10),D(10),999,999)
        self.assertEqual(freshness(b,NOW),"missing_book_receipt")
    def test_depth_and_lots(self):
        with self.assertRaisesRegex(NativeInputError,"missing_depth"):order(quote(b=book(depth="2")))
        with self.assertRaisesRegex(NativeInputError,"min_lot"):order(quote(),qty="1.01")
    def test_only_usd_usdt(self):
        with self.assertRaisesRegex(NativeInputError,"unsupported_route"):order(quote("EUR"))
    def test_depeg_and_independent_risk_mark(self):
        cross=NativeQuote("kraken","USDTZUSD","USDT","USD",book(".97",".98"))
        self.assertEqual(usd_liquidation_value(100,"USDT",NOW,cross),D(97))
        self.assertEqual(usd_liquidation_value(100,"USD",NOW),D(100))
        with self.assertRaisesRegex(NativeInputError,"missing_usdt_usd"):usd_liquidation_value(100,"USDT",NOW)
    def test_negative_edge_not_a_profit(self):
        self.assertEqual(expected_net(".6",1,1,".15",".15"),D("-.1"))
    def test_original_balances_unchanged(self):
        c={("mexc","USDT"):D(20)};p={}
        apply(c,p,order(quote()))
        self.assertEqual(c,{("mexc","USDT"):D(20)});self.assertEqual(p,{})
