import unittest,tempfile
from pathlib import Path
from decimal import Decimal as D
from paper_trading.native_epoch_execution import NativeEpochExecutor
from paper_trading.native_epoch_rehearsal import cash_conversion,install_rehearsal
from paper_trading.native_cutover_preflight import read_snapshot
from paper_trading.native_cutover_plan import plan_cutover
from paper_trading.native_currency import NativeInputError
from paper_trading.v2_risk import loss_limit
from test_native_epoch_rehearsal88 import fixture,Cross,row,NOW

class NativeRisk(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup)
        self.path=Path(t.name)/"cutover-rehearsal88"/"paper_v2.sqlite3"
        fixture(self.path);r=read_snapshot(self.path);cross=Cross()
        self.plan=plan_cutover(r,now=NOW,usd_chf=cross,cash_receipt=cash_conversion(r,row(),cross,NOW),quotes={})
        install_rehearsal(self.path,r,self.plan)
        self.e=NativeEpochExecutor(self.path,clock=lambda:NOW,grant_reader=lambda _:None)
    def observe(self,equity,at):
        with self.e.transaction() as db:
            epoch,plan=self.e.epoch(db)
            return self.e.observe_risk(db,epoch,plan,D(equity),at)
    def test_high_water_and_restart(self):
        a=self.observe("150",NOW)
        b=self.observe("130",NOW+1)
        self.assertEqual(a["peak_usd_minor"],15000)
        self.assertEqual(b["peak_usd_minor"],15000)
        self.assertEqual(loss_limit(13000,15000,b["day_open_usd_minor"]),"drawdown_limit")
        self.e=NativeEpochExecutor(self.path,clock=lambda:NOW+2,grant_reader=lambda _:None)
        self.assertEqual(self.observe("140",NOW+2)["peak_usd_minor"],15000)
    def test_daily_reset_and_loss(self):
        self.observe("150",NOW)
        a=self.observe("160",86401.)
        b=self.observe("151",86402.)
        self.assertEqual(a["day_open_usd_minor"],16000)
        self.assertEqual(b["day_open_usd_minor"],16000)
        self.assertEqual(loss_limit(15100,16000,16000),"daily_loss_limit")
    def test_clock_regression_and_tamper(self):
        self.observe("150",NOW+1)
        with self.assertRaises(NativeInputError):self.observe("160",NOW)
        with self.e.transaction() as db:
            db.execute("UPDATE native_risk_observations SET day_open_minor=1")
        with self.assertRaisesRegex(NativeInputError,"native_risk_anchor_mismatch"):self.e.verify()
