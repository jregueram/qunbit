import tempfile
import unittest
from pathlib import Path
from decimal import Decimal as D
from unittest.mock import patch

from backend.identity import Denied
from paper_trading.campaign_limits import allowance, snapshot
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book, SCALE
from tests.test_v2_engine import Advisor, Frames


class CampaignLimitsTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home=Path(tmp.name)
        (home/"paper-campaign-seed.json").write_text('{"initial_chf_cents":10000}')
        self.feed=Frames()
        self.engine=Engine(home,Advisor(),feed=self.feed,clock=lambda:self.feed.now,autonomous_paper=True)
        self.orders=self.engine.market_orders
        def price(key):
            venue,base=key.split(":")
            book=Book(D("1"),D("1.0001"),D(200),D(200),self.feed.now,self.feed.now,self.feed.now)
            return dict(market_key=key,market_id=base,venue=venue,base=base,quote="CHF",
                        source="fixture",native_depth=book.record()),book
        mock=patch.object(self.orders,"quote_book",side_effect=price)
        mock.start()
        self.addCleanup(mock.stop)

    def test_fee_and_stale_preview_and_independent_venue_limit(self):
        def preview(key,n): return self.orders.preview(key,"buy",str(n))["quote_id"]
        def commit(key,n,tag): return self.orders.execute(key,"buy",str(n),tag,preview(key,n))
        with self.assertRaisesRegex(Denied,"comisiones"):
            preview("gate:AAA",15)
        with self.assertRaisesRegex(Denied,"Ruta paper no compatible"):
            preview("other:AAA",10)
        stale=preview("kraken:AAA",10)
        receipt=commit("gate:AAA",14,"campaign-order-1")
        self.assertEqual(receipt["campaign_limits"]["order_cost_cents"],receipt["gross_chf"]*100+receipt["fee_chf"]*100)
        with self.assertRaisesRegex(Denied,"comisiones"):
            self.orders.execute("kraken:AAA","buy","10","campaign-order-2",stale)
        commit("gate:BBB",14,"campaign-order-3")
        with self.assertRaisesRegex(Denied,"comisiones"):
            preview("gate:CCC",7)
        preview("kraken:CCC",7)
        self.engine._verify()

    def test_core_and_extended_asset_venue_aggregate_after_partial_sale(self):
        with self.engine._conn(True) as db:
            db.execute("INSERT INTO fills VALUES(1,1,'BTC','buy',?,'1',1000,10,1,'k')",(10*SCALE,))
            db.execute("INSERT INTO fills VALUES(2,2,'BTC','sell',?,'1',500,5,2,'j')",(5*SCALE,))
            state=snapshot(db,{'CHF':9490,'BTC':5*SCALE},{'BTC':D(1)},10000)
            self.assertEqual(allowance(state,"BTC","other")["asset_room_cents"],995)
            self.assertEqual(allowance(state,"ETH","kraken")["venue_room_cents"],2995)

    def test_core_order_is_resized_to_fifteen_including_entry_fee(self):
        with self.engine._conn(True) as db:
            holdings=dict(db.execute("SELECT asset,units FROM wallet"))
            account=dict(db.execute("SELECT * FROM portfolio").fetchone())
            books=self.feed.snapshot()
            marks={asset:b.mid for asset,b in books.items()}
            with patch("learning.qwen_rules.record_decision") as recorded:
                result=self.engine._consider(db,"BTC","buy",1,self.feed.now,books["BTC"],holdings,marks,account,D("0.8"))
            self.assertEqual(result,"filled")
            cost=db.execute("SELECT gross+fee FROM fills").fetchone()[0]
            self.assertTrue(0<cost<=1500)
            facts=recorded.call_args.args[2]["evidence"]["campaign_limits"]
            self.assertEqual((facts["order_cost_cents"],facts["permitted_cents"]),(cost,1500))

    def test_core_executes_in_the_same_tick_without_models_and_records_authority(self):
        import json
        import sqlite3
        from contextlib import closing
        directory=self.engine.directory
        (directory/"qwen-pretrade.json").write_text("{}")
        books=self.feed.snapshot()
        marks={asset:b.mid for asset,b in books.items()}
        with self.engine._conn(True) as db:
            holdings=dict(db.execute("SELECT asset,units FROM wallet"))
            account=dict(db.execute("SELECT * FROM portfolio").fetchone())
            outcome=self.engine._consider(db,"BTC","buy",20,self.feed.now,books["BTC"],holdings,marks,account,D(".8"))
            self.assertEqual(outcome,"filled")
            fill_at=db.execute("SELECT at FROM fills WHERE cycle=20").fetchone()[0]
        with closing(sqlite3.connect(directory/"qwen-final.sqlite3")) as db:
            at,raw=db.execute("SELECT at,body FROM decisions WHERE id='core/BTC/20/buy'").fetchone()
            proof=json.loads(raw)["pretrade_consensus"]
            self.assertEqual(at,fill_at)
            self.assertEqual(proof["policy"],"hp-specialists-on-demand-v1")
            self.assertFalse(proof["routing_evidence"]["participants"])
            self.assertLessEqual(proof["finished"],fill_at)

    def test_in_kind_funding_is_counted_with_existing_kraken_positions(self):
        with self.engine._conn(True) as db:
            db.execute("INSERT INTO funding VALUES('deposit','BTC',?,800,'2026-12-04T00:00:00+00:00')",(8*SCALE,))
            state=snapshot(db,{'CHF':10000,'BTC':8*SCALE},{'BTC':D(1)},10800)
            self.assertTrue(state["valid"])
            self.assertEqual(allowance(state,"BTC","other")["asset_room_cents"],820)
