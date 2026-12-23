import unittest
from unittest.mock import patch
from decimal import Decimal as D
from backend.identity import Denied
from paper_trading.native_currency import NativeQuote,FeePolicy,NativeInputError
from paper_trading.native_l2_depth88 import L2,Level
from paper_trading.native_epoch_execution import NativeEpochExecutor
from paper_trading.native_cutover_preflight import read_snapshot
from test_native_owner_runtime88 import OwnerRuntime
from test_native_epoch_rehearsal88 import NOW
class Manual(OwnerRuntime):
    def setUp(self):
        super().setUp()
        self.r=dict(venue="kraken",market_key="kraken:XUSD",base="X",quote="USD",source="fixture")
        self.depth=L2("kraken","kraken:XUSD","X","USD",NOW,
                       (Level(D("4.99"),D(100),NOW),),(Level(D("5"),D(100),NOW),))
        self.q=NativeQuote("kraken","kraken:XUSD","X","USD",self.depth.top(NOW))
        self.policy=FeePolicy(D(".001"),D(".01"),D(".0005"),D(".01"))
        self.rules=dict(lot_step="1",min_quantity="1",min_notional="1")
        self.marks={("kraken","kraken:XUSD"):self.q}
        self.depth_marks={("kraken","kraken:XUSD"):(self.depth,self.policy,self.rules)}
    def context(self):
        return patch.object(self.engine.native_runtime,"manual_context",return_value=(self.r,self.q,self.depth,self.marks,None,self.depth_marks,self.policy,self.rules))
    def test_existing_manual_routes_no_fake_consensus(self):
        with self.context():
            p=self.engine.market_orders.preview("kraken:XUSD","buy","1")
            self.assertEqual(p["currency"],"USD");self.assertNotIn("price_chf",p)
            args=("kraken:XUSD","buy","1","manual-request01",p["quote_id"])
            r=self.engine.market_orders.execute(*args)
            self.assertEqual(r,self.engine.market_orders.execute(*args))
            self.assertEqual(r["origin"],"manual")
            with self.assertRaises(Denied):self.engine.market_orders.execute("kraken:XUSD","buy","2","manual-request01",p["quote_id"])
        self.assertEqual(self.engine.native_runtime.authority.executor.verify()["fills"],1)
        self.assertEqual(read_snapshot(self.path)["source_sha256"],self.src["source_sha256"])
    def test_automatic_cannot_use_manual_ticket(self):
        e=self.engine.native_runtime.authority.executor
        p=e.quote(self.q,"buy","1",self.policy,origin="manual",depth=self.depth,**self.rules)
        with self.assertRaisesRegex(NativeInputError,"native_order_origin"):
            e.execute("manual-request02",p["ticket_id"],self.q,self.policy,depth=self.depth,**self.rules)
    def test_manual_cannot_use_automatic_ticket(self):
        e=self.engine.native_runtime.authority.executor
        p=e.quote(self.q,"buy","1",self.policy,depth=self.depth,**self.rules)
        with self.assertRaisesRegex(NativeInputError,"native_order_origin"):
            e.execute("manual-request03",p["ticket_id"],self.q,self.policy,depth=self.depth,manual_owner=True,**self.rules)
    def test_manual_emergency_latch(self):
        with self.context():
            p=self.engine.market_orders.preview("kraken:XUSD","buy","1")
            self.engine.halt()
            with self.assertRaises(Denied):
                self.engine.market_orders.execute("kraken:XUSD","buy","1","manual-request04",p["quote_id"])
