import unittest,tempfile
from pathlib import Path
from decimal import Decimal as D
from dataclasses import replace
from paper_trading.native_currency import NativeInputError
from paper_trading.native_l2_depth88 import L2,Level
from paper_trading.native_epoch_rehearsal import cash_conversion,install_rehearsal
from paper_trading.native_cutover_preflight import read_snapshot
from paper_trading.native_cutover_plan import plan_cutover
from test_native_epoch_rehearsal88 import fixture,Cross,row,NOW

class CashL2(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.path=Path(t.name)/"cutover-rehearsal88"/"paper_v2.sqlite3"
        fixture(self.path)
        self.receipt=read_snapshot(self.path)
        self.depth=L2("kraken","kraken:USDCHF","USD","CHF",NOW,
                      (Level(D(".85"),D("1000"),NOW-1),),
                      (Level(D(".851"),D("10"),NOW-1),Level(D(".852"),D("200"),NOW-1)))
        self.cross=Cross(book=self.depth.top(NOW))
    def cash(self):
        return cash_conversion(self.receipt,row(),self.cross,NOW,depth=self.depth)
    def plan(self,cash):
        return plan_cutover(self.receipt,now=NOW,usd_chf=self.cross,cash_receipt=cash,quotes={},cash_depth=self.depth)
    def test_multi_level_and_idempotence(self):
        cash=self.cash()
        self.assertEqual(len(cash["levels"]),2)
        self.assertGreater(D(cash["received_usd"]),10)
        self.assertEqual(sum(D(cash[k]) for k in ("gross_chf","fee_chf","rounding_loss_chf")),D("100"))
        plan=self.plan(cash)
        self.assertEqual(install_rehearsal(self.path,self.receipt,plan),"rehearsed")
        self.assertEqual(install_rehearsal(self.path,self.receipt,plan),"already_rehearsed")
        self.assertEqual(read_snapshot(self.path)["source_sha256"],self.receipt["source_sha256"])
    def test_tampered_levels(self):
        cash=self.cash()
        cash["levels"][1]["quantity"]="1"
        with self.assertRaisesRegex(NativeInputError,"cash_l2_receipt_mismatch"):
            self.plan(cash)
    def test_stale_second_level(self):
        self.depth=replace(self.depth,asks=(self.depth.asks[0],replace(self.depth.asks[1],at=NOW-61)))
        with self.assertRaises(NativeInputError):self.cash()
    def test_missing_depth_evidence(self):
        cash=self.cash()
        with self.assertRaisesRegex(NativeInputError,"cash_depth_evidence_missing"):
            plan_cutover(self.receipt,now=NOW,usd_chf=self.cross,cash_receipt=cash,quotes={})
    def test_shallow_depth(self):
        self.depth=replace(self.depth,asks=(self.depth.asks[0],replace(self.depth.asks[1],quantity=D("1"))))
        with self.assertRaises(NativeInputError):self.cash()
