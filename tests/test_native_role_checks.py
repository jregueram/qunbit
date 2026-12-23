import json
import unittest

from agents.role_checks import NATIVE_SPECS, INSUFFICIENT, exercise, materialize
from agents.native_trade_evidence import calculate


class NativeExercises(unittest.TestCase):
    def check(self, role, metrics, status="funcional"):
        row = dict(native_specialist=True, status=status, metrics=metrics, summary="PRIVADO")
        ex = exercise(role, row, "f"*64)
        self.assertEqual(ex, exercise(role, json.dumps(row), "f"*64))
        public = json.dumps(ex)
        for secret in ("PRIVADO", "1234.567", "CHF"):
            self.assertNotIn(secret, public)
        return materialize(ex, ex["expected"])

    def test_grounded_for_all_native_roles(self):
        cases = {
            3: (dict(usd_eur_spread_pp=.5), 0),
            6: (dict(mean_brier=.2,empirical_brier=.3), 1),
            7: (dict(accepted_timely=0,physical_sample=3), 2),
            8: (dict(max_age_s=2,median_age_s=2), 2),
            10: (dict(z_score=-1.2), 1),
            14: (dict(buys=2,sells=1,receipt_count=3), 0),
            15: (dict(turnover_by_year={"2026":{"USDT":1234.567}}), 1),
            17: (dict(selected="PRIVADO",unit_cost_quote={"PRIVADO":1234.567,"other":2}), 1),
            18: (dict(route_count=2,edge_quote=-1234.567), 1),
            19: (dict(vol_recent=.3,vol_baseline=.2), 0),
            20: (dict(pearson=-.72), 1),
            21: (dict(changed=1,pairs=8), 1),
            23: (dict(complete=True), 0),
            25: (dict(min_edge_required_bps={"PRIVADO":1234.567}), 0),
            26: (dict(checked=3,crossed=["PRIVADO"],older_than_60s_or_future=[]), 0),
            28: (dict(quick_check="ok"), 0),
            29: (dict(recent_hit_rate=.6,prior_hit_rate=.4), 0),
            30: (dict(mean_brier=.3,baseline_brier=.25), 0),
            31: (dict(review_rows=100), 0),
            32: (dict(version=25,last_label=0), 1),
            33: (dict(mean_long_advantage=-1234.567), 1),
            34: (dict(beats_references=False), 1),
            35: (dict(engine="deterministic"), 0),
            38: (dict(paper_fees_by_currency={"USD":1234.567,"USDT":.6}), 0),
        }
        self.assertEqual(set(cases), set(NATIVE_SPECS))
        for role, (metrics, index) in cases.items():
            with self.subTest(role=role):
                metrics["private"] = "PRIVADO"
                self.assertEqual(self.check(role,metrics), NATIVE_SPECS[role][3][index])
                self.assertEqual(self.check(role,metrics,"sin datos"), INSUFFICIENT)
                self.assertEqual(self.check(role,{}), INSUFFICIENT)

    def test_unsafe_or_incomplete_evidence(self):
        for role, metrics in [
            (6, dict(mean_brier=float("nan"), empirical_brier=.1)),
            (7, dict(accepted_timely=1,physical_sample=0)),
            (14, dict(buys=7,sells=2,receipt_count=2)),
            (15, dict(turnover_by_year={"2026":{"CHF":1234.567}})),
            (17, dict(selected="PRIVADO",unit_cost_quote={"other":2})),
            (18, dict(route_count=1,edge_quote=1234.567)),
            (20, dict(pearson=1.001)),
            (21, dict(changed=5,pairs=4)),
            (23, dict(complete="PRIVADO")),
            (25, dict(min_edge_required_bps={"PRIVADO":"1234.567"})),
            (26, dict(checked=2,crossed="PRIVADO",older_than_60s_or_future=[])),
            (28, dict(quick_check="PRIVADO")),
            (32, dict(version=0,last_label=1)),
            (35, dict(engine="PRIVADO")),
            (38, dict(paper_fees_by_currency={"USD":-1234.567})),
        ]:
            with self.subTest(role=role):
                self.assertEqual(self.check(role, metrics), INSUFFICIENT)

    def test_trade_outputs_and_legacy_contract(self):
        roles = calculate(dict(version=1, at=1800000000, buckets=[[2027,"USD",2,2,"1234.567","2","0"]]))
        for role, report in roles.items():
            self.assertNotEqual(self.check(role, report["metrics"]), INSUFFICIENT)
        original = dict(status="funcional",metrics={"turnover_chf":{"2026":12}})
        legacy = exercise(15, original, "fp")
        self.assertEqual(legacy, exercise(15, dict(original, native_specialist=False), "fp"))
        self.assertIn("turnover_chf", legacy["evidence"])
