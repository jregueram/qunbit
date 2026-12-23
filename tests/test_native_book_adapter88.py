import unittest
from decimal import Decimal as D
from paper_trading.native_currency import NativeQuote,NativeInputError
from paper_trading.native_book_adapter import native_book,funded_route
from paper_trading.v2_market import Book
NOW=10000.
def book(age=1):
    return Book(D("1"),D("1.01"),D("100"),D("100"),NOW-age,NOW-age,NOW)
def row(q="USDT"):
    return dict(venue="mexc",market_id="X"+q,market_key="mexc:X"+q,base="X",quote=q,manual_available=True)
class NativeAdapter(unittest.TestCase):
    def test_native_reads_only_one_book(self):
        for ccy in ("USD","USDT"):
            calls=[]
            def fetch(v,s):calls.append((v,s));return book()
            q=native_book(row(ccy),fetch=fetch,clock=lambda:NOW)
            self.assertEqual(calls,[("mexc","X"+ccy)])
            self.assertEqual(funded_route(q,ccy,NOW).legs,1)
    def test_no_chf_request(self):
        calls=[]
        with self.assertRaisesRegex(NativeInputError,"unsupported_route"):
            native_book(row("CHF"),fetch=lambda *a:calls.append(a),clock=lambda:NOW)
        self.assertEqual(calls,[])
    def test_wrong_market_key(self):
        r=row();r["market_key"]="gate:XUSDT"
        with self.assertRaisesRegex(NativeInputError,"invalid_market_identity"):
            native_book(r,fetch=lambda *a:book(),clock=lambda:NOW)
    def test_future_and_stale(self):
        for age,reason in ((-1,"future_timestamp"),(61,"native_stale")):
            with self.assertRaisesRegex(NativeInputError,reason):
                native_book(row(),fetch=lambda *a:book(age),clock=lambda:NOW)
    def test_cross_venue_rejected(self):
        n=native_book(row(),fetch=lambda *a:book(),clock=lambda:NOW)
        f=NativeQuote("kraken","kraken:USDTUSD","USDT","USD",book())
        with self.assertRaisesRegex(NativeInputError,"cross_venue_funding"):funded_route(n,"USD",NOW,f)
    def test_same_venue_explicit_cross(self):
        n=native_book(row(),fetch=lambda *a:book(),clock=lambda:NOW)
        f=NativeQuote("mexc","mexc:USDTUSD","USDT","USD",book())
        self.assertEqual(funded_route(n,"USD",NOW,f).legs,2)
    def test_unavailable_catalog(self):
        r=row();r["manual_available"]=False
        with self.assertRaisesRegex(NativeInputError,"market_not_executable"):
            native_book(r,fetch=lambda *a:book(),clock=lambda:NOW)

    def test_wait_never_changes_source_timestamps(self):
        ticks=[NOW]; waits=[]
        def wait(s):waits.append(s);ticks[0]+=s
        original=book(-1.5)
        result=native_book(row(),fetch=lambda *a:original,clock=lambda:ticks[0],wait=wait)
        self.assertIs(result.book,original)
        self.assertEqual(waits,[1.5])
    def test_wait_limit(self):
        waits=[]
        with self.assertRaisesRegex(NativeInputError,"future_timestamp"):
            native_book(row(),fetch=lambda *a:book(-2.01),clock=lambda:NOW,wait=waits.append)
        self.assertEqual(waits,[])
    def test_wait_does_not_accept_unadvanced_clock(self):
        with self.assertRaisesRegex(NativeInputError,"future_timestamp"):
            native_book(row(),fetch=lambda *a:book(-1),clock=lambda:NOW,wait=lambda s:None)
    def test_wait_not_allowed_if_other_side_would_expire(self):
        q=Book(D("1"),D("1.01"),D("100"),D("100"),NOW+1.5,NOW-59,NOW)
        waits=[]
        with self.assertRaisesRegex(NativeInputError,"future_timestamp"):
            native_book(row(),fetch=lambda *a:q,clock=lambda:NOW,wait=waits.append)
        self.assertEqual(waits,[])

    def test_existing_order_path_distinguishes_native_and_fx(self):
        from paper_trading.valuation_marks import StaleValuationInput
        err=StaleValuationInput(row(),book(),book(61),now=NOW)
        self.assertEqual(err.failures,{"settlement_fx":"native_stale"})
        self.assertTrue(err.native_fresh)
        err=StaleValuationInput(row(),book(-1),book(),now=NOW)
        self.assertEqual(err.failures,{"native":"future_timestamp"})
        self.assertFalse(err.native_fresh)
