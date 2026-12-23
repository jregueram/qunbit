from decimal import Decimal as D
from paper_trading.native_currency import NativeInputError
from paper_trading.native_l2_depth88 import L2,Level
from paper_trading.native_market_context import market_context
from test_native_epoch_authorization88 import Producer

class Catalog:
    def __init__(self,rows):self.rows={r["market_key"]:r for r in rows}
    def lookup(self,key,now):return self.rows.get(key)

class TestContext(Producer):
    def row(self,m,b,c):
        return dict(venue="kraken",market_key="kraken:"+m,market_id=m,base=b,quote=c,
            manual_available=True,catalog_observed_at=self.now,quantity_step="1",min_quantity="1",min_quote="1")
    def depth(self,r,*,clock):
        now=clock()
        return L2(r["venue"],r["market_key"],r["base"],r["quote"],now,
                  (Level(D("4.99"),D(100),now),),(Level(D("5"),D(100),now),))
    def test_native(self):
        r=self.row("XUSD","X","USD")
        _,_,marks,fx,depth=market_context(self.a,Catalog([r]),r,fetch=self.depth)
        self.assertIsNone(fx);self.assertEqual(len(marks),1);self.assertEqual(set(marks),set(depth))
    def test_cross(self):
        r=self.row("XUSDT","X","USDT")
        with self.assertRaisesRegex(NativeInputError,"native_catalog_identity"):
            market_context(self.a,Catalog([r]),r,fetch=self.depth)
        cross=self.row("USDTZUSD","USDT","USD")
        _,_,marks,fx,depth=market_context(self.a,Catalog([r,cross]),r,fetch=self.depth)
        self.assertEqual(fx.base,"USDT");self.assertEqual(len(depth),2)

    def test_malformed_provider_data_is_local_to_its_market(self):
        from paper_trading.native_l2_depth88 import fetch_l2
        a=self.row("XUSD","X","USD")
        b=self.row("YUSD","Y","USD")
        cat=Catalog([a,b])
        with self.e.transaction() as db:
            for r in (a,b):
                db.execute("INSERT INTO native_positions VALUES(?,?,?,?,?,?)",
                           ("kraken",r["market_key"],r["base"],"USD",1,100000000))
        def provider(row,*,clock):
            if row["base"]=="X":
                return fetch_l2(row,fetch=lambda *args:{"result":{"XUSD":{"asks":[[]]}}},clock=clock)
            return self.depth(row,clock=clock)
        _,_,marks,_,_=market_context(self.a,cat,None,fetch=provider,partial=True)
        self.assertEqual(set(marks),{("kraken","kraken:YUSD")})
        with self.assertRaisesRegex(NativeInputError,"provider_depth_invalid"):
            market_context(self.a,cat,a,fetch=provider)
