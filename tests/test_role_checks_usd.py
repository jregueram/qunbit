"""Standard USD specialists in the portable kernel and replay of pre-kernel checks."""
import json
import unittest

from agents.role_checks import exercise, materialize, INSUFFICIENT, SPECS, USD_ACCOUNT_SPECS
from agents.role_retry import question as retry_question
from scripts import specialist_kernel as kernel


class StandardUsdChecks(unittest.TestCase):
    @staticmethod
    def reports(cash=1234.567, invested=17.25):
        account = dict(reference="USD", mode="paper", cash_usd=cash, equity_usd=cash+invested,
                       balances=[dict(asset="USD_cash", value_usd=cash),
                                 dict(asset="PRIVATE_MARKET", value_usd=invested)])
        market = dict(history={"venue:ABC_USDT":[1,2], "venue:DEFUSD":[3,3], "venue:XYZUSD":[2,3]})
        standard = {k:dict(data=data, source="fixture", kind="simulación", quality="fixture",
                           data_at="2026-12-20T10:00:00+00:00") for k,data in
                    (("account",account), ("market",market))}
        packet = dict(version=kernel.VERSION, roles=[1,*USD_ACCOUNT_SPECS], standard=standard)
        return kernel.calculate(kernel.unpack(kernel.pack(packet)))

    def conclusion(self, role, record):
        ex = exercise(role, record, "d"*64)
        self.assertEqual(ex, exercise(role, json.dumps(record), "d"*64))
        question = retry_question(role, ex)
        for hidden in ("CHF","francos","PRIVATE_MARKET","1234.567","17.25","venue:"):
            self.assertNotIn(hidden, json.dumps(ex) + question)
        return materialize(ex, ex["expected"])

    def test_real_kernel_output_no_amounts_or_market_names(self):
        reports = self.reports()
        self.assertEqual(len(reports), 8)
        for role, report in reports.items():
            with self.subTest(role=role):
                self.assertIs(report["native_specialist"], False)
                self.assertEqual(report["status"], "funcional")
                self.assertNotEqual(self.conclusion(int(role), report), INSUFFICIENT)
        self.assertIn("más señales de compra", self.conclusion(1, reports["1"]))
        self.assertIn("supera", self.conclusion(9, reports["9"]))
        self.assertIn("más de la mitad", self.conclusion(11, reports["11"]))
        self.assertIn("positiva", self.conclusion(16, reports["16"]))
        self.assertIn("pierde", self.conclusion(22, reports["22"]))

    def test_all_cash_and_no_cash_are_distinct(self):
        cash = self.reports(invested=0)
        self.assertIn("conserva", self.conclusion(22, cash["22"]))
        no_cash = self.reports(cash=0)
        self.assertIn("menos de la mitad", self.conclusion(11, no_cash["11"]))
        self.assertIn("falta de efectivo", self.conclusion(24, no_cash["24"]))
        self.assertIn("coincide", self.conclusion(9, no_cash["9"]))
        neither = self.reports(cash=0, invested=0)
        self.assertEqual(self.conclusion(11, neither["11"]), INSUFFICIENT)
        self.assertIn("cero", self.conclusion(16, neither["16"]))
        half = self.reports(cash=50, invested=50)
        self.assertIn("exactamente la mitad", self.conclusion(11, half["11"]))

    def test_missing_or_inconsistent_evidence_is_not_answered(self):
        for role, fields in (
            (1, {"signals":{"asset":"guess"}}),
            (9, {"post_gap_equity_usd":30}),
            (9, {"post_gap_equity_usd":30,"post_gap_maintenance_usd":-1}),
            (11, {"weights":{"USD_cash":1.1},"equity_usd":100}),
            (11, {"weights":{"CHF":1},"equity_usd":100}),
            (12, {"reconciled":"no"}),
            (13, {"veto":1}),
            (16, {"total_chf":1234.567}),
            (16, {"total_usd":float("nan")}),
            (22, {"change_usd":True}),
            (24, {"eligible":False,"cash_cents":1}),
        ):
            with self.subTest(role=role):
                source = dict(native_specialist=False, status="funcional", metrics=dict(fields, reference="USD"))
                self.assertEqual(self.conclusion(role,source), INSUFFICIENT)
        for role, source in self.reports().items():
            self.assertEqual(self.conclusion(int(role),dict(source,status="sin datos")), INSUFFICIENT)

    def test_untagged_records_replay_the_original_question(self):
        for role, report in self.reports().items():
            del report["native_specialist"]
            self.assertEqual(exercise(int(role), report, "h")["question"], SPECS[int(role)][0])
        chf = dict(status="funcional",native_specialist=False,metrics=dict(reference="CHF",total_chf=10))
        ex = exercise(16,chf,"old")
        self.assertEqual(ex["question"], SPECS[16][0])
        self.assertEqual(materialize(ex,ex["expected"]), SPECS[16][3][0])
