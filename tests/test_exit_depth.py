import tempfile
import unittest
from decimal import Decimal as D
from unittest.mock import patch

from backend.identity import Denied
from paper_trading import v2_liquidity
from paper_trading.market_orders import converted, remaining_levels
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book, SCALE
from paper_trading.v2_sizing import size_order
from tests.test_v2_engine import Advisor, Frames


class ExitDepth(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.feed = Frames()
        self.engine = Engine(root.name, Advisor(), feed=self.feed, clock=lambda:self.feed.now)
        self.engine.cost_guard = True

    def book(self, bid_size, ask_size=1000, price="10"):
        t = self.feed.now
        return Book(D(price), D(price) * D("1.0001"), D(bid_size), D(ask_size), t, t, t)

    def test_sizing_reserves_bid_room_for_held_units_and_continues_to_sell(self):
        opts = dict(cash=1000000, equity=1000000, held=4*SCALE, quantity_step="0.5",
                    require_exit_depth=True)
        self.assertEqual(size_order(self.book("5.3"),"buy",.1,**opts).qty, SCALE)
        self.assertEqual(size_order(self.book("4"),"buy",.1,**opts).reason,"exit_depth")
        self.assertEqual(size_order(self.book("4"),"sell",.1,**opts).qty,4*SCALE)
        self.assertGreater(size_order(self.book("5.3"),"buy",.1,
                                      **{**opts,"require_exit_depth":False}).qty,SCALE)

    def test_external_rejects_lost_exit_depth_on_commit_without_touching_wallet_or_bid(self):
        orders=self.engine.market_orders
        key="gate:TEST_CHF"
        def quote(_):
            book=self.book(3)
            return {"venue":"gate", "base":"TEST", "quote":"CHF", "market_key":key,
                    "market_id":"TEST_CHF", "native_depth":book.record(),"source":"libro de prueba"},book
        with patch.object(orders,"quote_book",side_effect=quote):
            ticket=orders.preview(key,"buy","5")
            with self.assertRaisesRegex(Denied,"cerrar la posición"):
                orders.execute(key,"buy","5","auto-buy-depth-test",ticket["quote_id"],
                               committee_receipt={"side":"buy"})
        with self.engine._conn() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM market_fills").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM market_used_levels").fetchone()[0],0)

    def test_same_usd_bid_cannot_fund_both_core_and_converted_exit(self):
        t = self.feed.now
        native, fx = self.book(100), self.book(5000,price=".85")
        row = dict(venue="gate", base="TEST",quote="USD",market_key="gate:TEST_USD",
                   native_depth=native.record(),fx_depth=fx.record(),fx_rules={
                       "min_quote":".5","min_quantity":"1","quantity_step":".001"})
        with self.engine._conn(True) as db:
            v2_liquidity.spend(db,"USD","sell",fx.bid,t)
            with self.assertRaisesRegex(Denied,"utilizó este nivel"):
                remaining_levels(db,row,"sell",5*SCALE,persist_observations=False)
            self.assertEqual(len(remaining_levels(db,row,"buy",5*SCALE,persist_observations=False)),2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM market_used_levels").fetchone()[0],0)
            self.assertTrue(converted(native,fx).current(t))

    def test_retired_touch_and_older_intermediate_quote_cannot_restore_capacity(self):
        key="gate:TEST_CHF"
        def row(at, bid):
            bid=D(bid)
            return {"market_key":key,"native_depth":Book(bid,bid+D(".01"),D(10),D(10),at,at,at).record()}
        with self.engine._conn(True) as db:
            db.execute("INSERT INTO market_used_levels VALUES(?,?,?,?,?,NULL)",(key,"sell","10","3",100))
            remaining_levels(db,row(110,"9"),"sell",SCALE)
            for at, bid in [(105,"10"),(104,"9.5"),(110,"10")]:
                with self.assertRaisesRegex(Denied,"libro anterior"):
                    remaining_levels(db,row(at,bid),"sell",7*SCALE,persist_observations=False)
            self.assertEqual(len(remaining_levels(db,row(111,"10"),"sell",10*SCALE)),1)
