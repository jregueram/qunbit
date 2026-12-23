import unittest
from decimal import Decimal as D
from paper_trading.native_currency import FeePolicy,NativeInputError,NativeQuote
from paper_trading.native_l2_depth88 import Level,L2,fetch_l2,consume,net_sale,mark_inventory
from paper_trading.native_cutover_preflight import fingerprint,reconcile
from paper_trading.native_cutover_plan import plan_cutover
from paper_trading.native_epoch_rehearsal import cash_conversion
from test_native_epoch_rehearsal88 import Cross,row,NOW

P=FeePolicy(D(".001"),D(".01"),D(".0005"),D(".01"))
def l2(base="X",currency="USDT",venue="mexc",bids=None,asks=None):
    return L2(venue,venue+":"+base+currency,base,currency,NOW,
              tuple(Level(D(p),D(q),t) for p,q,t in (bids or [("5","1",NOW-1),("4.9","10",NOW-1)])),
              tuple(Level(D(p),D(q),t) for p,q,t in (asks or [("5.1","10",NOW-1)])))
def pos(b,q):
    return dict(market=b.market,venue=b.venue,base=b.base,quote=b.currency,units=int(D(q)*100000000),scale=100000000)
def cross():
    return l2("USDT","USD","kraken",bids=[(".99","8",NOW-1),(".98","100",NOW-1)],asks=[("1","100",NOW-1)])
class Depth(unittest.TestCase):
    def test_multilevel(self):
        v,s=consume(l2(),"sell",2,NOW)
        self.assertEqual(v,D("9.9"));self.assertEqual(len(s),2)
    def test_stale_level(self):
        b=l2(bids=[("5","1",NOW-1),("4.9","10",NOW-61)])
        with self.assertRaisesRegex(NativeInputError,"native_stale"):consume(b,"sell",2,NOW)
    def test_future_level(self):
        b=l2(bids=[("5","1",NOW-1),("4.9","10",NOW+1)])
        with self.assertRaisesRegex(NativeInputError,"future_timestamp"):consume(b,"sell",2,NOW)
    def test_duplicate_price(self):
        with self.assertRaisesRegex(NativeInputError,"unordered_or_duplicate"):consume(l2(bids=[("5","1",NOW),("5","2",NOW)]),"sell",2,NOW)
    def test_insufficient_depth(self):
        with self.assertRaisesRegex(NativeInputError,"insufficient_multilevel_depth"):consume(l2(),"sell",12,NOW)
    def test_net_cost(self):
        r=net_sale(l2(),D(2),P,NOW)
        self.assertEqual(r["gross"],"9.89");self.assertEqual(r["fee"],"0.01");self.assertEqual(r["net"],"9.88")
    def test_cross_aggregate(self):
        a,b=l2(),l2("Y")
        r=mark_inventory([pos(a,"2"),pos(b,"2")],{a.market:a,b.market:b},{a.market:P,b.market:P},NOW,cross(),P)
        self.assertEqual(D(r["native_net"]["USDT"]),D("19.76"))
        self.assertEqual(len(r["cross"]["levels"]),2)
        self.assertFalse(r["settlement_authorized"])
    def test_same_book_no_double_count(self):
        a=l2()
        with self.assertRaisesRegex(NativeInputError,"insufficient_multilevel_depth"):
            mark_inventory([pos(a,"6"),pos(a,"6")],{a.market:a},{a.market:P},NOW,cross(),P)
    def test_native_fetch(self):
        calls=[]
        def get(url,params):
            calls.append((url,params))
            return {"timestamp":int((NOW-1)*1000),"bids":[["5","1"],["4.9","10"]],"asks":[["5.1","10"]]}
        r=fetch_l2(dict(venue="mexc",market_key="mexc:XUSDT",market_id="XUSDT",base="X",quote="USDT",manual_available=True),fetch=get,clock=lambda:NOW)
        self.assertEqual(len(r.bids),2);self.assertEqual(calls[0][1]["limit"],20)
        self.assertEqual(r.top(NOW).bid_size,D(1))
    def test_migration_depth_mark(self):
        s=dict(schema=1,legacy_reference="CHF",wallet=[{"asset":"CHF","units":9000},{"asset":"@mexc:XUSDT","units":200000000}],
            funding=[dict(id="genesis",asset="CHF",units=10000,value_cents=10000)],fills=[],
            market_fills=[dict(request_id="r",wallet_asset="@mexc:XUSDT",side="buy",units=200000000,gross=995,fee=5)],
            instruments=[dict(wallet_asset="@mexc:XUSDT",market_key="mexc:XUSDT",label="X")],
            portfolio=[dict(id=1,peak=10000,day_open=10000,halted=0)],cycle=[dict(id=1,equity=10000)])
        receipt=dict(source=s,source_sha256=fingerprint(s),reconciliation=reconcile(s))
        a=l2();fx=cross();old=Cross();cash=cash_conversion(receipt,row(),old,NOW)
        native=NativeQuote(a.venue,a.market,a.base,a.currency,a.top(NOW))
        peg=NativeQuote(fx.venue,fx.market,fx.base,fx.currency,fx.top(NOW))
        plan=plan_cutover(receipt,now=NOW,usd_chf=old,cash_receipt=cash,quotes={a.market:native},
            usdt_usd=peg,retain_positions=True,depth_books={a.market:a},depth_policies={a.market:P},depth_cross=fx,depth_cross_policy=P)
        self.assertEqual(plan["positions"][0]["units"],200000000)
        self.assertIsNotNone(plan["depth_net_mark"])
        self.assertEqual(plan["risk"]["mark_type"],"multilevel_net_rehearsal")
        self.assertTrue(plan["risk"]["new_buys_blocked"])
        self.assertFalse(plan["depth_net_mark"]["settlement_authorized"])
