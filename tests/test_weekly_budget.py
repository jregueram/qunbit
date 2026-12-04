import sqlite3
import unittest
from types import SimpleNamespace

from paper_trading import weekly_budget as budget


class Budget(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(budget.SCHEMA)
        self.week = SimpleNamespace(buy_policy=lambda *_: {
            "allow":False, "cap_pct":0, "crypto_cap_pct":0, "source":"weekly_physical", "job_id":"test-job"})
        self.vote = {"asset":"BTC", "side":"buy", "factor":0.8, "veto":False, "applied":5}
        self.market = {"venue":"kraken","base":"BTC","quote":"CHF"}

    def read(self, day):
        return budget.effective(self.db, self.week, "BTC", "crypto", day*budget.DAY, self.vote, "core/BTC")

    def fill(self, day, side, prior, amount, gross, route="core/BTC"):
        budget.record_fill(self.db, asset="BTC", route=route, side=side, prior_units=prior, units=amount,
                           gross=gross, fee=10, market=self.market, now=day*budget.DAY)

    def pair(self, day, proceeds):
        self.fill(day+0.1, "buy", 0, 100, 10000)
        self.fill(day+0.2, "sell", 100, 100, proceeds)

    def test_hardware_cash_target_and_tactical_committee_are_distinct(self):
        result = self.read(5)
        self.assertEqual((result["budget_mode"],result["cap_pct"],result["weekly_asset_pct"],result["job_id"]),
                         ("pilot",0.8,0,"test-job"))
        self.vote["factor"]=0.5
        self.assertEqual(self.read(5)["crypto_cap_pct"],0.5)
        for field, value in (("veto",True),("side","sell"),("asset","ETH"),("applied",0)):
            with self.subTest(field=field):
                prior = self.vote[field]
                self.vote[field]=value
                self.assertFalse(self.read(5)["allow"])
                self.vote[field]=prior

    def test_costs_partial_sales_inherited_units_and_manual_intervention(self):
        self.fill(1,"sell",100,100,11200)
        self.fill(2,"buy",0,100,10000)
        self.fill(2.2,"sell",100,50,5100,None)
        self.fill(2.3,"sell",50,50,5300)
        self.fill(3,"buy",0,100,10000)
        self.fill(3.2,"sell",100,50,5050)
        self.assertEqual(self.read(4)["evidence_days"],0)
        self.fill(4.5,"sell",50,50,5050)
        # 100 cents gross gain minus 80+41+41 cents reserved across the three fills.
        self.assertEqual(self.db.execute("SELECT net FROM budget_episodes").fetchone()[0], -62)
        self.assertEqual(self.read(4)["evidence_days"],0)
        self.assertLess(self.read(5)["cap_pct"],0.8)

    def test_graduation_is_forward_only_scope_limited_and_reversible(self):
        for day in range(1,21):
            self.pair(day,10400)
        adaptive=self.read(20)
        self.assertEqual((adaptive["budget_mode"],adaptive["positive_blocks"]),("adaptive",19))
        released=self.read(21)
        self.assertEqual((released["budget_mode"],released["cap_pct"],released["crypto_cap_pct"]),("validated",None,None))
        self.vote["asset"]="ETH"
        other=budget.effective(self.db,self.week,"ETH","crypto",21*budget.DAY,self.vote,"core/ETH")
        self.assertEqual(other["evidence_days"],0)
        self.vote["asset"]="BTC"
        self.pair(21,6700)
        self.assertEqual(self.read(22)["budget_mode"],"adaptive")
        self.assertEqual(self.read(82)["budget_mode"],"pilot")

    def test_same_day_is_one_observation_and_two_halves_must_contribute(self):
        for _ in range(21):
            self.pair(1,10400)
        self.assertEqual(self.read(2)["evidence_days"],1)
        for day in range(2,31):
            self.pair(day,11000 if day<16 else 10000)
        self.assertIsNotNone(self.read(31)["cap_pct"])

    def test_expired_week_cannot_be_treated_as_an_observed_cash_allocation(self):
        self.week.buy_policy=lambda *_: {"allow": False, "source":"weekly_inputs_pending"}
        self.assertFalse(self.read(1)["allow"])
        for day in range(1,21):
            self.pair(day,10400)
        self.assertEqual(self.read(21)["budget_mode"],"validated")

    def test_open_loss_cannot_hide_behind_twenty_profitable_days(self):
        from decimal import Decimal as D
        from paper_trading.v2_market import Book, SCALE
        for day in range(1,21):
            self.pair(day,10400)
        self.fill(21, "buy", 0, SCALE, 50000)
        now = 21*budget.DAY+1
        def mode(price):
            quote = Book(D(price),D(price),D(10),D(10),now,now,now)
            return budget.effective(self.db,self.week,"BTC","crypto",now,self.vote,"core/BTC",
                                    market=self.market,book=quote)["budget_mode"]
        self.assertEqual(mode("500"), "validated")
        self.assertEqual(mode("430"), "adaptive")


class CoreIntegration(unittest.TestCase):
    def test_a_real_committee_can_buy_on_zero_week_and_receipt_matches_ledger(self):
        # Reuse the two-venue engine fixture and run the actual transactional step.
        from tests.test_weekly_buy_policy import WeeklyBuyPolicy
        fixture=WeeklyBuyPolicy()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.regime([0,0,0])
        fixture.tick()
        votes={a:{s:{"asset":a,"side":s,"factor":0.8,"veto":False,"applied":2,"contributors":[]}
                  for s in ("buy","sell")} for a in fixture.feed.mid}
        from unittest.mock import patch
        with patch.object(fixture.advisor,"committees",return_value=votes,create=True):
            result=fixture.tick()
        self.assertTrue(any(result["decisions"][a]=="filled" for a in ("BTC","ETH")))
        bought=[a for a in ("BTC","ETH") if result["decisions"][a]=="filled"]
        record=result["screen"][bought[0]]
        self.assertEqual(record["weekly_policy"]["budget_mode"],"pilot")
        self.assertLessEqual(result["aggregate_risk"]["directional_crypto_chf"],80)
        with fixture.engine._conn() as db:
            row=db.execute("SELECT route FROM budget_inventory WHERE asset=?",(bought[0],)).fetchone()
            self.assertEqual(row[0],"core/"+bought[0])
