import unittest
from contextlib import closing
from decimal import Decimal as D
import sqlite3

from paper_trading.native_currency import NativeQuote,NativeInputError
from paper_trading.native_l2_depth88 import Level,L2
from test_native_epoch_authorization88 import Producer
from test_native_epoch_rehearsal88 import NOW


class L2Execution(Producer):
    def make_depth(self,*,bid_second="4.98",ask_second="5.005"):
        depth=L2("kraken","kraken:XUSD","X","USD",self.now,
            (Level(D("4.99"),D(1),self.now-1),Level(D(bid_second),D(10),self.now-1)),
            (Level(D("5"),D(1),self.now-1),Level(D(ask_second),D(10),self.now-1)))
        return NativeQuote(depth.venue,depth.market,depth.base,depth.currency,depth.top(self.now)),depth

    def buy(self):
        q,depth=self.make_depth()
        t=self.e.quote(q,"buy","2",self.p,depth=depth,**self.rules)
        self.a.authorize("request01",t["ticket_id"],self.signal(t))
        r=self.e.execute("request01",t["ticket_id"],q,self.p,depth=depth,**self.rules)
        return t,r,q,depth

    def test_multilevel_purchase_and_sale_actual_authority(self):
        t,r,q,d=self.buy()
        self.assertEqual(len(r["depth_levels"]),2)
        self.assertEqual(sum(D(x["quantity"]) for x in r["depth_levels"]),D(2))
        self.assertEqual(self.e.execute("request01",t["ticket_id"],q,self.p,depth=d,**self.rules),r)
        s=self.e.quote(q,"sell","2",self.p,depth=d,**self.rules)
        a=self.a.authorize("request02",s["ticket_id"],self.signal(s))
        self.assertIsNotNone(a["grant"])
        rec=self.e.execute("request02",s["ticket_id"],q,self.p,depth=d,**self.rules)
        self.assertEqual(len(rec["depth_levels"]),2)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM native_positions").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM native_depth_usage").fetchone()[0],4)
            self.assertEqual(db.execute("SELECT count(*) FROM native_order_fills").fetchone()[0],2)

    def test_liquidity_not_reused_on_second_quote(self):
        _,_,q,d=self.buy()
        t=self.e.quote(q,"buy","1",self.p,depth=d,**self.rules)
        self.assertEqual(t["intent"]["depth_levels"][0]["price"],"5.005")
        self.assertEqual(t["intent"]["depth_levels"][0]["previous_spent"],"1")

    def test_depth_mode_cannot_change(self):
        q,d=self.make_depth()
        t=self.e.quote(q,"buy","1",self.p,depth=d,**self.rules)
        self.a.authorize("request01",t["ticket_id"],self.signal(t))
        with self.assertRaisesRegex(NativeInputError,"native_depth_mode_changed"):
            self.e.execute("request01",t["ticket_id"],q,self.p,**self.rules)

    def test_worse_depth_requote_no_fill(self):
        q,d=self.make_depth()
        t=self.e.quote(q,"buy","2",self.p,depth=d,**self.rules)
        self.a.authorize("request01",t["ticket_id"],self.signal(t))
        worse,depth=self.make_depth(ask_second="5.05")
        with self.assertRaisesRegex(NativeInputError,"native_requote"):
            self.e.execute("request01",t["ticket_id"],worse,self.p,depth=depth,**self.rules)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM native_depth_usage").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM native_order_fills").fetchone()[0],0)

    def test_rollback_all_levels_on_failed_receipt(self):
        q,d=self.make_depth()
        t=self.e.quote(q,"buy","2",self.p,depth=d,**self.rules)
        self.a.authorize("request01",t["ticket_id"],self.signal(t))
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("CREATE TRIGGER reject_test_l2 BEFORE INSERT ON native_order_fills BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.e.execute("request01",t["ticket_id"],q,self.p,depth=d,**self.rules)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM native_depth_usage").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT used FROM native_order_tickets WHERE id=?",(t["ticket_id"],)).fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM native_positions").fetchone()[0],0)

    def test_restart_replays_l2_depth_and_wallet(self):
        self.buy()
        from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
        again=NativeRehearsalAuthority(self.path,account_scope="owner-test",clock=lambda:self.now)
        self.assertEqual(again.executor.verify()["fills"],1)
        self.assertEqual(again.executor.verify()["positions"],1)

    def test_l2_replay_rejects_consumed_level_corruption(self):
        self.buy()
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE native_depth_usage SET spent='0' WHERE price='5.005'")
        with self.assertRaisesRegex(NativeInputError,"native_depth_replay_mismatch"):self.e.verify()
