import tempfile,unittest,sqlite3
from pathlib import Path
from decimal import Decimal as D
from uuid import uuid4
from backend.community import Community
from backend import native_member_runtime as n
from paper_trading.native_l2_depth88 import L2,Level
from paper_trading.native_currency import NativeInputError
class Catalog:
    def __init__(self,now):
        self.rows={}
        for base,quote,key in [(a,"USD","kraken:"+a+"USD") for a in n.ASSETS]+[("USD","CHF","kraken:USDCHF")]:
            self.rows[key]=dict(venue="kraken",market_key=key,market_id=key.split(":")[1],base=base,quote=quote,
                manual_available=True,catalog_observed_at=now,quantity_step="0.00000001",min_quantity="0.00000001",min_quote=".01")
    def lookup(self,key,now):return self.rows.get(key)
class Member(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup)
        self.now=10000.
        self.c=Community(Path(t.name)/"community.sqlite3",Path(t.name)/"unused.sqlite3",clock=lambda:self.now)
        self.a=self.c.user(self.c.register("a@example.org","alice","long-secure-test-password-1"))
        self.b=self.c.user(self.c.register("b@example.org","bob","long-secure-test-password-2"))
        self.catalog=Catalog(self.now);self.c.native_catalog=self.catalog;self.c.native_fetch=self.fetch
        self.mapping={a:"kraken:"+a+"USD" for a in n.ASSETS};self.cross="kraken:USDCHF"
    def fetch(self,r,*,clock):
        now=clock();p=D(".85") if r["quote"]=="CHF" else D("1") if r["base"]=="USDT" else D("5")
        return L2(r["venue"],r["market_key"],r["base"],r["quote"],now,
                   (Level(p,D(100000),now),),(Level(p+D(".001"),D(100000),now),))
    def install(self):
        self.source=self.c.native_rehearsal_source(self.a)
        return n.install(self.c,self.a,self.source["source_sha256"],catalog=self.catalog,mapping=self.mapping,
                books={self.cross:self.fetch(self.catalog.rows[self.cross],clock=self.c.clock)},cross_key=self.cross)
    def test_existing_api_native_and_isolation(self):
        self.assertEqual(self.install(),"activated")
        self.assertEqual(self.c.me(self.a)["reference"],"USD")
        self.assertNotIn("cash_chf",self.c.me(self.a))
        self.assertEqual(self.c.me(self.b)["cash_chf"],100)
        body=dict(asset="BTC",percent=25,request_id=str(uuid4()))
        r=self.c.allocate(self.a,body);self.assertEqual(self.c.allocate(self.a,body),r)
        m=self.c.me(self.a);self.assertEqual(m["asset"],"BTC");self.assertEqual(len(m["trades"]),1)
        self.assertEqual(self.c.native_rehearsal_source(self.a),self.source)
        self.assertEqual(self.c.paper_chart(self.a)["state"]["native_portfolio"]["reference"],"USD")
        self.assertEqual(self.c.me(self.b)["trades"],[])
        self.assertEqual(self.install(),"already_active")
    def test_legacy_frozen_only_for_migrated(self):
        self.install()
        with self.assertRaises(sqlite3.IntegrityError):
            with self.c.db(True) as db:db.execute("UPDATE investors SET cash=1 WHERE id=?",(self.a["id"],))
        with self.c.db(True) as db:db.execute("UPDATE investors SET cash=1 WHERE id=?",(self.b["id"],))
    def test_usdt_separate_and_usd_cash(self):
        self.install()
        self.c.allocate(self.a,dict(asset="USDT",percent=25,request_id=str(uuid4())))
        m=self.c.me(self.a);self.assertEqual(m["asset"],"USDT")
        self.assertTrue(any(x["currency"]=="USDT" for x in m["native_portfolio"]["balances"]))
        self.c.allocate(self.a,dict(asset="USD",percent=100,request_id=str(uuid4())))
        self.assertIsNone(self.c.me(self.a)["asset"])
    def test_no_mutation_stale_source(self):
        s=self.c.native_rehearsal_source(self.a)
        with self.assertRaisesRegex(NativeInputError,"native_member_source_changed"):
            n.install(self.c,self.a,"0"*64,catalog=self.catalog,mapping=self.mapping,books={},cross_key=self.cross)
        self.assertFalse(n.active(self.c,self.a))
