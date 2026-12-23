import unittest,sqlite3
from contextlib import closing
from decimal import Decimal as D
from paper_trading.native_currency import NativeQuote,FeePolicy
from paper_trading.native_l2_depth88 import Level,L2
from paper_trading.native_signal_scan import NativeScanTerms
from paper_trading.v2_opportunities import scan

NOW=10000.
class NativeScan(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE native_depth_usage(venue TEXT,market TEXT,side TEXT,price TEXT,spent TEXT,observed REAL)")
        self.d=L2("kraken","kraken:XUSD","X","USD",NOW,
            (Level(D("4.99"),D(1),NOW-1),Level(D("4.98"),D(100),NOW-1)),
            (Level(D("5"),D(1),NOW-1),Level(D("5.005"),D(100),NOW-1)))
        self.q=NativeQuote(self.d.venue,self.d.market,self.d.base,self.d.currency,self.d.top(NOW))
        self.p=FeePolicy(D(".001"),D(".01"),D(".0005"),D(".01"))
        self.rules=dict(lot_step="1",min_quantity="1",min_notional="1")
    def terms(self,**kwargs):
        return NativeScanTerms(self.db,self.q,self.d,policy=self.p,rules=self.rules,now=NOW,
            **dict(dict(cash=D(80),equity=D(100),held=0,side="buy",stress_fraction=D(".002")),**kwargs))
    def run_scan(self,t,**kwargs):
        return scan(self.q.market,[4.,4.1,4.2,4.3,4.4],self.q.book,now=NOW,signal="buy",
            held_units=0,can_buy=True,autonomous=True,allocation_fraction=.12,native_terms=t,
            **dict(dict(cash_chf=None,equity_chf=None),**kwargs))
    def test_roundtrip_matches_stop_instead_of_trusting_top_bid(self):
        # Tight spread at the top hides steep slippage across the rest of the lot.
        self.d=L2("kraken","kraken:XUSD","X","USD",NOW,
            (Level(D("4.99"),D(1),NOW-1),Level(D("4.60"),D(100),NOW-1)),
            self.d.asks)
        self.q=NativeQuote(self.d.venue,self.d.market,self.d.base,self.d.currency,self.d.top(NOW))
        self.assertIsNone(self.terms().plan(".50")[0].reason)
        self.assertEqual(self.terms(protect_entry=True).plan(".50")[0].reason,"initial_liquidation_loss")
        self.assertIsNone(self.terms(protect_entry=True).plan(".06")[0].reason)
        self.assertIsNone(self.terms(protect_entry=True,held=1000000000,side="sell").plan(1)[0].reason)

    def test_gross_fee_and_exact_stop(self):
        from paper_trading.native_position_protection import inside_loss_limit
        from types import SimpleNamespace
        buy=SimpleNamespace(gross=D("99.50"),fee=D(".50"),currency="USD")
        sale=SimpleNamespace(gross=D("97.50"),fee=D(".50"))
        self.assertFalse(inside_loss_limit(buy,sale,None,NOW))
        sale.gross+=D(".01")
        self.assertTrue(inside_loss_limit(buy,sale,None,NOW))

    def test_existing_scanner_outputs_native_currency(self):
        r=self.run_scan(self.terms())
        s=r["selected"]
        self.assertIsNotNone(s);self.assertEqual(s["currency"],"USD")
        self.assertNotIn("gross_chf",s);self.assertNotIn("fee_chf",s)
        self.assertEqual(D(s["quantity"]),D(2))
    def test_legacy_amount_cannot_mix(self):
        with self.assertRaises(ValueError):self.run_scan(self.terms(),cash_chf=80)
    def test_depth_and_cost_dedup(self):
        p,_,cost,ordinary,_=self.terms(stress_fraction=D(".008")).plan(.12)
        self.assertIsNone(p.reason);self.assertEqual(p.qty,200000000)
        self.assertGreaterEqual(cost,ordinary)
    def test_no_cash_no_order(self):
        self.assertIsNone(self.run_scan(self.terms(cash=D(0)))["selected"])
    def test_depth_already_consumed(self):
        self.db.execute("INSERT INTO native_depth_usage VALUES(?,?,?,?,?,?)",
            ("kraken","kraken:XUSD","buy","5","1",NOW-1))
        p,_,_,_,_=self.terms().plan(.12)
        self.assertIsNone(p.reason);self.assertGreater(p.price,D("5.005"))
    def test_legacy_scan_retains_fields(self):
        r=scan("X",[4.,4.1,4.2,4.3,4.4],self.q.book,now=NOW,signal="buy",cash_chf=80,
            equity_chf=100,held_units=0,can_buy=True,autonomous=True,allocation_fraction=.12)
        if r["selected"]:self.assertIn("gross_chf",r["selected"])
