"""Round-trip through the HP review and the shared paper wallet in an isolated account."""
from contextlib import closing
from datetime import datetime
import json
import sqlite3
import unittest

from backend.qwen_peer import await_pretrade
from unittest.mock import patch
from agents import opportunity_routing
from paper_trading.universe_strategy import UniverseStrategy
from tests import test_market_orders as order_fixtures


class AutonomousExecutionTests(unittest.TestCase):
    def setUp(self):
        fixture = order_fixtures.MarketOrderTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx = fixture
        fixture.engine.registry.quantum_profile = "committee_async_qpu"
        fixture.engine.autonomous_paper = True
        (fixture.path / "qwen-pretrade.json").write_text(json.dumps({"owner":"prueba","devices":["tablet","redmi"]}))

    def test_hp_automatically_buys_then_sells_with_no_device_votes(self):
        fx = self.fx
        for side in ("buy", "sell"):
            with self.subTest(side=side):
                key = "hp-roundtrip-" + side
                start = fx.feed.now
                first = fx.orders.preview(fx.key, side, "10", automatic=True)
                _, book = fx.orders.quote_book(fx.key)
                proposal = dict(at=start, action="pass", market=fx.key, side=side, quantity="10", physical=[],
                                evidence=dict(route="extended",expires=start+59, book=book.record(),
                                              gross_chf=str(first["gross_chf"]),fee_chf=str(first["fee_chf"])))
                grant=await_pretrade(fx.path,key,proposal,lambda:fx.feed.now)
                proof=grant["pretrade_consensus"]
                self.assertEqual((grant["action"],proof["votes"],proof["policy"]),("pass",[],opportunity_routing.POLICY))
                self.assertEqual(proof["routing_evidence"]["participants"],[])
                fx.feed.now += 30
                self.assertLess(datetime.fromisoformat(first["expires_at"]).timestamp(),fx.feed.now)
                renewed = fx.orders.preview(fx.key,side,"10",automatic=True)
                committee = dict(asset=fx.key, side=side, veto=False, factor=1, applied=9, signal_cycle=11,
                                 profile="committee_async_qpu",decision_at=start,expires_at=proof["expires"],
                                 quantum_status="sin_dictamen_qpu",qwen_final=grant)
                def execute():
                    return fx.orders.execute(fx.key,side,"10",key,renewed["quote_id"],committee_receipt=committee)
                receipt = execute()
                self.assertEqual((receipt["origin"],receipt["side"],receipt["execution"]),("automatic",side,"paper"))
                self.assertEqual(receipt["id"],execute()["id"])
                fx.feed.now += 1
        with fx.engine._conn() as db:
            rows=db.execute("SELECT side,gross,fee FROM market_fills ORDER BY at").fetchall()
            self.assertEqual([r["side"] for r in rows],["buy","sell"])
            self.assertEqual(fx.orders.position_units(fx.key),0)
            self.assertGreater(sum(r["fee"] for r in rows),0)
        fx.engine._verify()

    def test_only_expired_pending_attempt_is_closed_when_wallet_has_no_fill(self):
        fx=self.fx
        worker=UniverseStrategy(fx.engine,clock=lambda:fx.feed.now)
        with closing(sqlite3.connect(worker.path)) as db,db:
            for key,offset in (("expired-buy",-1),("still-valid",10)):
                db.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?,?)",
                           (key,fx.key,None,"buy",fx.feed.now-20,"pending",json.dumps({"expires_at":fx.feed.now+offset})))
        worker.reconcile()
        worker.reconcile()
        with closing(sqlite3.connect(worker.path)) as db:
            states=dict(db.execute("SELECT id,status FROM attempts"))
        self.assertEqual(states,{"expired-buy":"expired","still-valid":"pending"})
        self.assertEqual(fx.engine.state()["fill_count"],0)
