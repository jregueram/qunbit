import unittest
from dataclasses import dataclass
from decimal import Decimal as D
from paper_trading.v2_market import Book
from paper_trading.native_currency import NativeQuote,NativeInputError
from paper_trading.native_cutover_preflight import fingerprint,reconcile
from paper_trading.native_cutover_plan import plan_cutover

NOW=10000.
def book(bid,ask,size="1000",age=1):
    return Book(D(bid),D(ask),D(size),D(size),NOW-age,NOW-age,NOW)
@dataclass
class Cross:
    venue:str="kraken"
    market:str="kraken:USDCHF"
    base:str="USD"
    currency:str="CHF"
    book:Book=book(".8",".8")
def fixture():
    source=dict(legacy_reference="CHF",
        wallet=[dict(asset="CHF",units=8000),dict(asset="@gate:X_USDT",units=100000000)],
        funding=[dict(id="genesis",asset="CHF",units=10000,value_cents=10000)],
        fills=[],market_fills=[dict(request_id="r",wallet_asset="@gate:X_USDT",side="buy",units=100000000,gross=1990,fee=10)],
        instruments=[dict(wallet_asset="@gate:X_USDT",market_key="gate:X_USDT",label="X")],
        portfolio=[dict(id=1,peak=10000,day_open=10000,halted=0)],cycle=[dict(id=1,equity=9990)])
    receipt=dict(source=source,source_sha256=fingerprint(source),reconciliation=reconcile(source))
    cash=dict(source_sha256=receipt["source_sha256"],legacy_cash_minor=8000,fee_chf="0.80",received_usd="99",usd_chf_price=".8",market="kraken:USDCHF",venue="kraken",at=NOW)
    quotes={"gate:X_USDT":NativeQuote("gate","gate:X_USDT","X","USDT",book("20","21"))}
    fx=NativeQuote("kraken","kraken:USDTUSD","USDT","USD",book(".95",".96"))
    return receipt,dict(now=NOW,usd_chf=Cross(),cash_receipt=cash,quotes=quotes,usdt_usd=fx)
class CutoverPlan(unittest.TestCase):
    def test_exact_conservation_and_depeg(self):
        r,k=fixture();p=plan_cutover(r,**k)
        self.assertEqual(p["reference"],"USD")
        self.assertEqual(p["equity_usd_liquidation"],"118.00")
        self.assertEqual(p["positions"][0]["units"],100000000)
        self.assertEqual(p["risk"]["peak_usd_minor"],12500)
        self.assertEqual(p["balances"],[{"venue":"kraken","currency":"USD","amount":"99"}])
        self.assertEqual(p["plan_sha256"],fingerprint({a:b for a,b in p.items() if a!="plan_sha256"}))
    def test_source_change(self):
        r,k=fixture();r["source"]["wallet"][0]["units"]+=1
        with self.assertRaisesRegex(NativeInputError,"source_digest_mismatch"):plan_cutover(r,**k)
    def test_cash_renaming_fails(self):
        r,k=fixture();k["cash_receipt"]["received_usd"]="80"
        with self.assertRaisesRegex(NativeInputError,"cash_conversion_not_conserved"):plan_cutover(r,**k)
    def test_stale_cross(self):
        r,k=fixture();k["usd_chf"].book=book(".8",".8",age=61)
        with self.assertRaisesRegex(NativeInputError,"stale_cutover_cross"):plan_cutover(r,**k)
    def test_missing_native(self):
        r,k=fixture();k["quotes"]={}
        with self.assertRaisesRegex(NativeInputError,"native_market_missing"):plan_cutover(r,**k)
    def test_missing_usdt_cross(self):
        r,k=fixture();k["usdt_usd"]=None
        with self.assertRaisesRegex(NativeInputError,"missing_usdt_usd"):plan_cutover(r,**k)
    def test_insufficient_depth(self):
        r,k=fixture();k["quotes"]["gate:X_USDT"]=NativeQuote("gate","gate:X_USDT","X","USDT",book("20","21",size=".5"))
        with self.assertRaisesRegex(NativeInputError,"position_exit_depth_missing"):plan_cutover(r,**k)
    def test_legacy_halt_retained(self):
        r,k=fixture();r["source"]["portfolio"][0]["halted"]=1
        r["source_sha256"]=fingerprint(r["source"]);k["cash_receipt"]["source_sha256"]=r["source_sha256"]
        self.assertTrue(plan_cutover(r,**k)["risk"]["halted"])
