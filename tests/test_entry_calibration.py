import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

from backend.verdicts import readonly
from paper_trading.entry_calibration import COST_EVIDENCE, HORIZON, EntryCalibration, funds
from paper_trading.entry_fees import describe, entry_reserve
from paper_trading.market_orders import converted
from paper_trading.qpu_forward import ForwardStudy
from paper_trading.universe_strategy import UniverseStrategy
from paper_trading.v2_market import Book, SCALE


class CalibratedEntries(unittest.TestCase):
    def setUp(self):
        project = tempfile.TemporaryDirectory()
        self.addCleanup(project.cleanup)
        p = Path(project.name)
        self.wallet = p / "paper_v2.sqlite3"
        self.path = p / "universe-strategy.sqlite3"
        self.t = 1800000000
        self.worker = UniverseStrategy(SimpleNamespace(directory=p))
        self.cal = self.worker.calibration
        with closing(sqlite3.connect(self.wallet)) as db, db:
            db.execute(
                "CREATE TABLE market_used_levels(market_key,side,level,spent,observed,withdrawn)"
            )
            db.execute(
                "CREATE TABLE spent_levels(asset,side,price,spent_at,withdrawn_at)"
            )

    def sample(
        self, asset, mid, now, gross_depth="100000", *, venue="gate", basis=None
    ):
        key = f"{venue}:{asset}USDT"
        p = D(str(mid))
        native = Book(p - D(".005"), p + D(".005"), D(100), D(100), now, now, now)
        fx = Book(D(".99"), D("1.0"), D(gross_depth), D(gross_depth), now, now, now)
        meta = {
            "market_key": key,
            "source": venue + " · " + asset + "USDT × Kraken USDTCHF",
            "quote": "USDT",
            "native_depth": native.record(),
            "fx_depth": fx.record(),
            "fx_rules": {"quantity_step":"0.00000001","min_quantity":"5","min_quote":"0.5"},
        }
        end = int(now // 300) * 300
        bars = [(end - 300 * (5 - i), mid, now) for i in range(6)]
        return key, {
            "audit_depth": meta,
            "book": converted(native, fx),
            "bars": bars,
            "source": "serie de prueba",
            "row": {"venue":venue, "base": basis or asset, "quote": "USDT"},
        }

    def record(self, asset, when, *, venue="gate", basis=None, depth="100000", schedule=None):
        key, s = self.sample(asset, 10, when, depth, venue=venue, basis=basis)
        if schedule is None:
            schedule=describe(entry_reserve(s["row"]))
        with (
            closing(readonly(self.wallet)) as wallet,
            closing(sqlite3.connect(self.path)) as db,
            db,
        ):
            self.cal.record(
                db,
                wallet,
                key,
                key + str(when),
                s,
                {"quantity_before_qpu": "10", "signal_cycle": 7, "entry_fee_reserve":schedule},
                self.cal.state,
                when,
            )
        return key

    def mark(self, asset, mid, when, **more):
        key, s = self.sample(asset, mid, when, **more)
        with closing(sqlite3.connect(self.path)) as db, db:
            self.cal.observe(db, key, s["audit_depth"], s["book"], when)

    def cohort(self, block, price):
        for i, k in enumerate(("AAA", "BBB")):
            self.record(k, block + 10 + i)
            self.mark(k, price, block + HORIZON + 14 + i)

    def test_withdrawal_blocks_older_and_equal_quotes_on_both_legs_without_spending(self):
        for side, touch in (("buy", "ask"), ("sell", "bid")):
            for leg in ("native_depth", "fx_depth"):
                with self.subTest(side=side, leg=leg):
                    key, sample = self.sample("AAA", 10, self.t+105)
                    meta = sample["audit_depth"]
                    route = key if leg == "native_depth" else "kraken:USDTCHF"
                    price = format(D(meta[leg][touch]).normalize(), "f")
                    with closing(sqlite3.connect(self.wallet)) as db, db:
                        db.execute("DELETE FROM market_used_levels")
                        db.execute("INSERT INTO market_used_levels VALUES(?,?,?,?,?,?)",
                                   (route,side,price,"1",self.t+100,self.t+110))
                    with closing(readonly(self.wallet)) as wallet:
                        for offset, expected in ((105,False),(110,False),(111,True)):
                            _, observed = self.sample("AAA",10,self.t+offset)
                            self.assertEqual(funds(wallet,observed["audit_depth"],observed["book"],
                                                   side,10*SCALE),expected)
                        self.assertEqual(wallet.total_changes,0)

    def test_booked_gains_after_an_unaffordable_round_trip_retain_pilot_sizing(self):
        schedule = {"per_side_bps":[80,20], "basis":["spot","FX"], "schedule_checked":"2026-12-03"}
        for i in range(3):
            block = self.t + 2 * HORIZON * i
            for offset, asset in enumerate(("AAA","BBB")):
                self.record(asset, block + 10 + offset, venue="kraken", schedule=schedule)
                self.mark(asset, 10.2, block + HORIZON + 14 + offset, venue="kraken")
            state = self.cal.policy(block + 2 * HORIZON + 60)
            self.assertGreater(state["mean_booked_bps"], 0)
            self.assertLess(state["mean_net_bps"], 0)
            self.assertEqual(state["priced_with_fee_reserve"], 2)
        self.assertTrue(state["buys_allowed"])
        self.assertFalse(state["graduated"])
        self.assertEqual(state["negative_run"], 3)

    def test_three_nonoverlapping_losses_allow_pilot_and_three_prospective_wins_graduate(
        self,
    ):
        for i in range(6):
            block = self.t + 2 * HORIZON * i
            self.cohort(block, 9 if i < 3 else 11)
            early = self.cal.policy(block + 2 * HORIZON + 59)
            state = self.cal.policy(block + 2 * HORIZON + 60)
            self.assertEqual(state["priced"], 2)
            self.assertTrue(state["buys_allowed"])
            if i == 2:
                self.assertTrue(early["buys_allowed"])
            if i == 3:
                self.assertEqual(early["status"], "recopilando")
                self.cal = EntryCalibration(self.path, self.wallet)
                self.assertTrue(
                    self.cal.policy(block + 2 * HORIZON + 61)["buys_allowed"]
                )
        self.assertEqual(state["positive_run"], 3)
        self.assertTrue(self.cal.policy(self.t + 2 * HORIZON + 60)["buys_allowed"])
        self.assertTrue(self.cal.policy(self.t + 6 * HORIZON + 60)["buys_allowed"])

    def test_same_asset_repetitions_overlaps_and_incomplete_cohorts_are_not_extra_votes(
        self,
    ):
        b = self.t
        for i in range(5):
            self.record("AAA", b + 10 + i, venue=("gate" if i % 2 else "mexc"))
        self.mark("AAA", 9, b + HORIZON + 20, venue="gate")
        self.mark("AAA", 9, b + HORIZON + 20, venue="mexc")
        self.cohort(b + HORIZON, 9)
        self.cohort(b + 2 * HORIZON, 9)
        self.record("BBB", b + 2 * HORIZON + 23, venue="mexc")
        self.record("CCC", b + 2 * HORIZON + 24)
        self.record("DDD", b + 2 * HORIZON + 25)
        one = self.cal.policy(b + 2 * HORIZON + 60)
        self.assertEqual(
            (one["instruments"], one["priced"], one["negative_run"]), (1, 1, 0)
        )
        overlap = self.cal.policy(b + 3 * HORIZON + 60)
        self.assertTrue(overlap["overlap"])
        self.assertEqual(overlap["negative_run"], 0)
        partial = self.cal.policy(b + 4 * HORIZON + 60)
        self.assertFalse(partial["qualified"])
        self.assertTrue(partial["buys_allowed"])

    def test_only_three_independent_current_cost_blocks_graduate_and_recover_on_restart(self):
        unknown = {"per_side_bps":[10,10],"basis":["legacy","legacy"],"schedule_checked":"2025-01-01"}
        self.assertEqual(self.cal.published(self.t)["max_asset_pct"],1)
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("INSERT INTO entry_blocks VALUES(?,?,?)",
                       (self.t-2*HORIZON,self.t-1,json.dumps({"status":"admitiendo","positive_run":13,"buys_allowed":True})))
        self.assertEqual(self.cal.published(self.t)["max_asset_pct"],1)
        for i in range(6):
            block=self.t+2*HORIZON*i
            for n,a in enumerate(("AAA","BBB")):
                self.record(a,block+10+n,schedule=unknown if i<3 else None)
                self.mark(a,11,block+HORIZON+14+n)
            published=block+2*HORIZON+60
            state=self.cal.policy(published)
            self.assertEqual(state["max_asset_pct"],None if i==5 else 1)
            self.assertEqual(state["verified_under_current_costs"],2 if i>=3 else 0)
        restarted=EntryCalibration(self.path,self.wallet)
        self.assertEqual(restarted.published(published-1)["max_asset_pct"],1)
        self.assertTrue(restarted.published(published)["graduated"])
        self.assertEqual(restarted.published(published)["cost_evidence"],COST_EVIDENCE)
        for i in range(6,9):
            self.cohort(self.t+2*HORIZON*i,9)
        self.assertEqual(restarted.policy(self.t+18*HORIZON+60)["max_asset_pct"],1)

    def test_pilot_full_records_ordinary_shadow_before_dropping_buy_and_hardware_demand(self):
        now=self.t+11
        key,s=self.sample("AAA",10,now)
        p={key:{"side":"buy","net":2,"args":{"cash_chf":500},"series":[8,9,10]},
           "sell":{"side":"sell"}}
        reports={key:{"quantity_before_qpu":"12","entry_fee_reserve":describe(entry_reserve(s["row"]))}}
        state={"equity_chf":10000,"balances":[{"asset":"AAA","value_chf":60},{"asset":"AAA","value_chf":40}]}
        watch=self.worker.admit_entries({key:s},p,reports,{key:("buy",),"sell":("sell",)},now,state)
        self.assertEqual(set(p),{"sell"})
        self.assertEqual(set(watch),{"sell"})
        self.assertIsNone(reports[key]["quantity_before_qpu"])
        self.assertEqual(reports[key]["calibration_shadow_quantity"],"12")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT units FROM entry_probes WHERE market=?",(key,)).fetchone()[0],12*SCALE)

    def test_quote_before_horizon_and_too_late_and_depleted_shared_fx_are_excluded(
        self,
    ):
        b = self.t
        self.record("AAA", b + 10)
        self.mark("AAA", 20, b + HORIZON + 9)
        self.mark("AAA", 20, b + HORIZON + 71)
        self.record(
            "DDD", b + 10, depth="50"
        )  # USD conversion cannot fund the purchase.
        self.record("BBB", b + 10)
        self.mark("BBB", 20, b + HORIZON + 11, gross_depth="50")
        self.record("CCC", b + 10)
        with closing(sqlite3.connect(self.wallet)) as db, db:
            db.execute(
                "INSERT INTO market_used_levels VALUES('kraken:USDTCHF','sell','0.99','99990',?,NULL)",
                (b + HORIZON + 11,),
            )
        self.mark("CCC", 20, b + HORIZON + 11)
        out = self.cal.policy(b + 2 * HORIZON + 60)
        self.assertEqual(out["priced"], 0)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM entry_probes WHERE pnl IS NOT NULL"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM entry_probes WHERE reason='profundidad_salida'"
                ).fetchone()[0],
                2,
            )

    def test_restart_reinterprets_only_the_historical_loss_latch(self):
        old = {"buys_allowed": False, "graduated": False, "status": "proteccion",
               "negative_run": 3, "max_asset_pct": 0}
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO entry_blocks VALUES(?,?,?)", (self.t, self.t+1, json.dumps(old)))
        reopened = EntryCalibration(self.path,self.wallet).published(self.t+2)
        self.assertTrue(reopened["buys_allowed"])
        self.assertEqual((reopened["negative_run"],reopened["max_asset_pct"]), (3,1))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(json.loads(db.execute("SELECT body FROM entry_blocks").fetchone()[0]), old)

    def test_pilot_records_candidate_buys_and_preserves_sells_and_research_capacity(
        self,
    ):
        for i in range(3):
            self.cohort(self.t + 2 * HORIZON * i, 9)
        now = self.t + 6 * HORIZON + 61
        k, s = self.sample("CCC", 10, now)
        self.worker.engine.autonomous_paper = True
        proposals = {k: {"side": "buy"}, "gate:X": {"side": "sell"}}
        reports = {
            k: {"side": "buy", "quantity_before_qpu": "10", "signal_cycle": 8},
            "gate:X": {"side": "sell"},
        }
        watch = self.worker.admit_entries(
            {k: s}, proposals, reports, {k: ("buy",), "gate:X": ("sell",)}, now
        )
        self.assertEqual(set(proposals), {k, "gate:X"})
        self.assertIn("gate:X", watch)
        self.assertNotEqual(reports[k].get("status"), "proteccion_calibracion")
        with closing(sqlite3.connect(self.path)) as db:
            facts = json.loads(
                db.execute(
                    "SELECT facts FROM entry_probes WHERE market=?", (k,)
                ).fetchone()[0]
            )
            self.assertEqual(facts["policy"], "recopilando")
        # It only asks the shared book reader when the real exit horizon is due.
        self.assertIsNone(self.cal.claim(now + 899))
        self.assertEqual(self.cal.claim(now + 900), k)
        self.assertIsNone(self.cal.claim(now + 901))
        fresh = ForwardStudy(
            self.path, lambda: now + 901, lambda _: self.fail("Unexpected network read")
        )
        self.assertIsNone(fresh.claim(now + 901))
