from copy import deepcopy
import unittest
from paper_trading.v2_market import stamp
from backend.currency_reference import portfolio_reference,member_core
from paper_trading.v2_stream import PUBLIC_SOURCES

class Universe:
    def __init__(self,now):
        self.rows={}
        for key,base,counter,bid,ask in [
            ("kraken:USDCHF","USD","CHF",.8,.8),
            ("kraken:EURCHF","EUR","CHF",.9,.9),
            ("kraken:USDTZUSD","USDT","USD",.98,.98),
            ("kraken:USDTCHF","USDT","CHF",.784,.784)]:
            self.rows[key]=dict(venue="kraken",market_key=key,base=base,quote=counter,bid=bid,ask=ask,
                                source_at=now-2,received_at=now-1,expires_at=now+88,status="observed")
    def lookup(self,key,now=None):return self.rows.get(key)
class CurrencyReference(unittest.TestCase):
    def setUp(self):
        self.now=200000;self.u=Universe(self.now)
        self.s={"equity_chf":88,"capital_chf":100,"cash_chf":38,"pnl_chf":-12,
                "fees_chf":2.5,"asof":stamp(self.now)}
    def test_currency_equivalence_not_currency_exchange(self):
        old=deepcopy(self.s);r=portfolio_reference(self.s,self.u,self.now)
        self.assertEqual(self.s,old)
        self.assertEqual((r["primary"],r["secondary"],r["ledger"]),("USD","USDT","CHF"))
        self.assertEqual(r["values"]["USD"]["equity"],110)
        self.assertAlmostEqual(r["values"]["USDT"]["equity"],88/.784)
        self.assertAlmostEqual(r["usdt_usd"]["usd_per_usdt"],.98)
        self.assertEqual(r["values"]["CHF"]["pnl"],-12)
        self.assertEqual(r["values"]["USD"]["positions"],62.5)
        self.assertEqual(r["values"]["USD"]["capital"],125)
    def test_missing_or_stale_usdt_never_assumes_peg(self):
        for k in ("kraken:USDTZUSD","kraken:USDTCHF"):self.u.rows[k]["expires_at"]=self.now
        r=portfolio_reference(self.s,self.u,self.now)
        self.assertFalse(r["values"]["USDT"]["available"])
        self.assertIsNone(r["usdt_usd"])
        self.assertTrue(r["values"]["USD"]["available"])
    def test_direct_chf_fallback(self):
        del self.u.rows["kraken:USDTZUSD"]
        r=portfolio_reference(self.s,self.u,self.now)
        self.assertAlmostEqual(r["usdt_usd"]["usd_per_usdt"],.98)
    def test_reject_future_wrong_identity_and_crossed_quote(self):
        self.u.rows["kraken:USDTZUSD"]["base"]="USDC"
        self.u.rows["kraken:USDTCHF"]["bid"]=100
        self.u.rows["kraken:USDCHF"]["received_at"]=self.now+1
        r=portfolio_reference(self.s,self.u,self.now)
        self.assertFalse(r["values"]["USDT"]["available"])
        self.assertFalse(r["values"]["USD"]["available"])
    def test_core_preferred_and_freshness(self):
        s=dict(self.s,source=next(iter(PUBLIC_SOURCES)),books={"USD":{
            "bid":".85","ask":".85","bid_at":stamp(self.now-1),"ask_at":stamp(self.now-1)}})
        r=portfolio_reference(s,self.u,self.now)
        self.assertAlmostEqual(r["values"]["USD"]["equity"],88/.85)
        s["books"]["USD"]["bid_at"]=stamp(self.now-61)
        self.assertEqual(portfolio_reference(s,self.u,self.now)["values"]["USD"]["equity"],110)
    def test_missing_account_valuation_never_manufactured(self):
        r=portfolio_reference(dict(self.s,equity_chf=None,pnl_chf=None,valuation_fresh=False),self.u,self.now)
        self.assertIsNone(r["values"]["USD"]["equity"])
        self.assertIsNone(r["values"]["USD"]["positions"])
        self.assertIsNone(r["values"]["USDT"]["pnl"])
        self.assertFalse(r["valuation_fresh"])
    def test_without_public_data(self):
        r=portfolio_reference(self.s,None,self.now,core={})
        self.assertFalse(r["values"]["USD"]["available"])
        self.assertEqual(r["values"]["CHF"]["equity"],88)
