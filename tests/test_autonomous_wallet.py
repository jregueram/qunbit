"""Exercise the algorithmic paper profile through the actual wallet and order journal."""
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend.identity import Denied
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book, SCALE
from paper_trading.v2_sizing import size_order
from tests.test_v2_engine import Advisor, Frames


class AutonomousWalletTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.feed = Frames()
        self.engine = Engine(self.directory, Advisor(), feed=self.feed, clock=lambda: self.feed.now)
        self.engine.autonomous_paper = True
        self.engine.registry.quantum_profile = "committee_async_qpu"
        self.orders = self.engine.market_orders
        self.key = "kraken:ADACHF"
        self.book = Book(D("1"),D("1.0001"),D("20000"),D("20000"),self.feed.now,self.feed.now,self.feed.now)
        row = dict(base="ADA",quote="CHF",venue="kraken",market_key=self.key,market_id="ADACHF",
                   source="fixture",quantity_step=".00000001",min_quote=".01",min_quantity=".01",
                   native_depth=self.book.record())
        mocked = patch.object(self.orders, "quote_book", return_value=(row,self.book))
        mocked.start()
        self.addCleanup(mocked.stop)

    def settle(self, side, quantity, order_id):
        ticket = self.orders.preview(self.key,side,quantity,automatic=True)
        receipt = dict(asset=self.key,side=side,factor=1,veto=False,applied=1,signal_cycle=11,
                       decision_at=self.feed.now,expires_at=self.feed.now+10,
                       profile="committee_async_qpu",quantum_status="sin_dictamen_qpu")
        def submit():
            return self.orders.execute(self.key,side,quantity,order_id,ticket["quote_id"],
                                       committee_receipt=receipt)
        result = submit()
        self.assertEqual(result,submit())
        return result

    def test_full_balance_all_costs_and_sale_after_restart(self):
        self.engine.fund("CHF","0.01","deposit-test")
        cash = 1000001
        plan = size_order(self.book,"buy",1,cash=cash,equity=cash,held=0,autonomous=True)
        self.assertIsNone(plan.reason)
        self.assertEqual(plan.gross + plan.fee,cash)
        quantity = str(D(plan.qty)/SCALE)
        with self.assertRaises(Denied):
            self.orders.preview(self.key,"buy",quantity)
        buy = self.settle("buy",quantity,"autonomous-01")
        with self.engine._conn() as db:
            self.assertEqual(db.execute("SELECT units FROM wallet WHERE asset='CHF'").fetchone()[0],0)
        with self.assertRaises(Denied):
            self.orders.preview(self.key,"buy","1",automatic=True)
        with self.assertRaises(Denied):
            self.orders.preview(self.key,"sell",str(D(quantity)+1),automatic=True)
        restarted = Engine(self.directory,Advisor(),feed=self.feed,clock=lambda:self.feed.now)
        restarted._verify()
        self.assertEqual(restarted.market_orders.position_units(self.key),D(quantity))
        sale = self.settle("sell",quantity,"autonomous-02")
        self.assertEqual(self.orders.position_units(self.key),0)
        with self.engine._conn() as db:
            available = db.execute("SELECT units FROM wallet WHERE asset='CHF'").fetchone()[0]
            self.assertEqual(db.execute("SELECT count(*) FROM market_fills").fetchone()[0],2)
        self.assertEqual(available,round((sale["gross_chf"]-sale["fee_chf"])*100))
        self.assertLess(available, round((buy["gross_chf"]+buy["fee_chf"])*100))
        self.engine._verify()

    def test_lot_and_visible_depth_still_bind(self):
        with self.assertRaises(Denied):
            self.orders.preview(self.key,"buy","20001",automatic=True)
        with self.assertRaises(Denied):
            self.orders.preview(self.key,"buy","0.001",automatic=True)

    def test_owner_halt_blocks_pending_order_and_other_account_is_unaffected(self):
        ticket = self.orders.preview(self.key,"buy","5000",automatic=True)
        self.engine.halt()
        with self.assertRaises(Denied):
            self.orders.execute(self.key,"buy","5000","halted-000",ticket["quote_id"])
        with self.engine._conn() as db:
            self.assertEqual(db.execute("SELECT units FROM wallet WHERE asset='CHF'").fetchone()[0],1000000)
            self.assertEqual(db.execute("SELECT count(*) FROM market_fills").fetchone()[0],0)
        with TemporaryDirectory() as second:
            other = Engine(Path(second),Advisor(),feed=self.feed,clock=lambda:self.feed.now)
            with other._conn() as db:
                self.assertEqual(db.execute("SELECT halted FROM portfolio").fetchone()[0],0)

class PhysicalBoundsTests(unittest.TestCase):
    def test_autonomous_proposal_can_be_trimmed_on_both_sides(self):
        from paper_trading.v2_opportunities import scan
        now = 100
        book = Book(D("1"),D("1.0001"),D(20000),D(20000),now,now,now)
        common = dict(now=now,cash_chf=10000,equity_chf=10000,can_buy=True,
                      autonomous=True,allocation_fraction=.72)
        up = [.95+i*.001 for i in range(32)]
        down = [1.05-i*.001 for i in range(32)]
        buy = scan("ADA",up,book,signal="buy",held_units=0,provider_target_pct=8,**common)
        self.assertAlmostEqual(buy["selected"]["target_fraction"],.08)
        zero = scan("ADA",up,book,signal="buy",held_units=0,provider_target_pct=0,**common)
        self.assertIsNone(zero["selected"])
        sale = scan("ADA",down,book,signal="sell",held_units=9000,physical_target_pct=60,**common)
        units = D(sale["selected"]["quantity"])
        self.assertGreater(units,2999)
        self.assertGreaterEqual((9000-units)*book.mid,D(6000))

    def test_all_in_fx_affords_settlement_in_whole_quote_currency_lots(self):
        from paper_trading.market_orders import converted, fx_order_terms
        from paper_trading.v2_sizing import amount
        now = 100
        native = Book(D(1),D(1),D(9000),D(9000),now,now,now)
        fx = Book(D(1),D(1),D(9000),D(9000),now,now,now)
        market = dict(quote="USDT",native_depth=native.record(),fx_depth=fx.record(),
                      fx_rules=dict(quantity_step="3",min_quantity="3",min_quote="1"))
        book = converted(native,fx)
        qty = size_order(book,"buy",1,cash=10000,equity=10000,held=0,legs=2,
                         autonomous=True,fx_market=market).qty
        def total(units):
            conversion = fx_order_terms(market,"buy",units)
            _,gross,fee = amount(book,"buy",units,legs=2,settled_chf=D(conversion["settlement_chf"]))
            return gross+fee
        self.assertLessEqual(total(qty),10000)
        self.assertGreater(total(qty+1),10000)
