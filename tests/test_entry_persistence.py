import hashlib
import json
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from market_replay import entry_persistence as study
from paper_trading.v2_market import SCALE


class PersistenceTests(unittest.TestCase):
    def test_strictly_positive_two_and_three_interval_segments(self):
        # Two complete segments may include alternating intermediate moves.
        self.assertTrue(study.rising_legs([999, 100, 92, 102, 99, 97], Decimal(103)))
        self.assertFalse(study.rising_legs([100, 99, 100, 104, 106], Decimal(108)))
        self.assertFalse(study.rising_legs([100, 101, 105, 107, 108], Decimal(105)))
        self.assertFalse(study.rising_legs([100, 101, 99, 106, 108], Decimal(110)))
        self.assertFalse(study.rising_legs([90, 99, 100, 101], Decimal(102)))

    def test_gate_only_disables_buy_and_preserves_every_other_argument(self):
        previous = [100, 99, 99, 102, 103]
        book = SimpleNamespace(mid=Decimal(105))
        with patch.object(study, "scan", return_value={"selected": None}) as real:
            for signal, eligible, history, expected in (
                ("sell", True, previous, True),
                ("hold", True, previous, True),
                ("buy", True, previous, False),
                ("buy", True, [99, 101, 102, 101, 104], True),
                ("buy", False, [99, 101, 102, 101, 104], False),
            ):
                result = study.confirmed_scan("BTC", history, book, signal=signal, can_buy=eligible, cost_reserve=9)
                self.assertEqual(result, {"selected": None})
                real.assert_called_with("BTC", history, book, signal=signal, can_buy=expected, cost_reserve=9)

    def test_scanner_receives_31_previous_closes_without_repeating_decision_close(self):
        counts = study.prior.src.WARM + 3
        times = [i * 300 for i in range(counts)]
        bars = [[t, str(100 + i), str(100 + i), str(100 + i), str(100 + i), None, "20", 1]
                for i, t in enumerate(times)]
        with patch.object(study, "scan", wraps=study.scan) as observe:
            metrics = study.arm(times, {"BTC": bars}, study.prior.harness.SCENARIOS["paper_10bp"], True)
        self.assertEqual(metrics["closes"], 3)
        for i, call in enumerate(observe.call_args_list, start=study.prior.src.WARM):
            _, previous, book = call.args
            self.assertEqual(previous, [float(100 + n) for n in range(i - 31, i)])
            self.assertEqual(book.mid, Decimal(100 + i))
            self.assertTrue(call.kwargs["cost_reserve"])
        self.assertEqual(observe.call_count, 3)

    def test_exposure_includes_idle_closes_and_round_trips_at_recorded_price(self):
        times = [0, 300, 600, 900]
        bars = [[t, "10", "20", "9", mid, None, "200", 1] for t, mid in zip(times, ["10", "10", "12", "11"])]
        fills = [[300, "BTC", "buy", int(SCALE), 1000, 5, 300], [900, "BTC", "sell", int(SCALE), 1100, 5, 900]]
        out = study.exposure(times, {"BTC": bars}, fills, 0)
        self.assertEqual(out["mean_position_usd"], 5.5)
        self.assertEqual(out["ending_equity_cents"], study.prior.harness.INITIAL + 90)
        self.assertEqual(out["invested_closes"], 2)
        self.assertEqual(out["terminal_insufficient_depth"], [])
        self.assertAlmostEqual(out["mean_equity_exposed_pct"], (100 * 1000 / 999995 + 100 * 1200 / 1000195) / 4, places=6)
        with self.assertRaises(ValueError):
            study.exposure(times, {"BTC": bars}, list(reversed(fills)), 0)

    def test_terminal_coverage_uses_exact_depth_even_if_display_rounds_to_one(self):
        row = [[0, "10", "10", "10", "10", None, "200", 1]]
        for qty, flagged in ((int(SCALE) + 1, ["BTC"]), (int(SCALE), [])):
            fill = [[0, "BTC", "buy", qty, 1001, 5, 0]]
            self.assertEqual(study.exposure([0], {"BTC": row}, fill, 0)["terminal_insufficient_depth"], flagged)

    def test_no_promotion_from_known_weeks(self):
        for buys, pnl, delta, thin, decision in (
            (0, 0, 100, 0, "abstencion_sin_evidencia_de_inversion"),
            (1, -1, 100, 0, "descartada_en_esta_muestra"),
            (1, 2, 0, 0, "descartada_en_esta_muestra"),
            (1, 2, 1, 1, "ventaja_sin_liquidacion_completa_acreditada"),
            (1, 2, 1, 0, "requiere_replica_independiente_y_revision_de_riesgo"),
        ):
            summary = {
                "two_legs": {"total_buys": buys, "mean_weekly_net_pl_usd": pnl, "terminal_shortfall_weeks": thin},
                "reference": {"terminal_shortfall_weeks": 0},
                "mean_weekly_paired_difference_usd": delta,
            }
            self.assertEqual(study.conclusion(summary), decision)

    def test_published_results_reconcile_to_market_components_and_registered_primary_measure(self):
        result = json.loads(study.REPORT.read_bytes())
        quarterly_reference = json.loads(study.prior.REPORT.read_bytes())["weeks"]
        protocol_digest = hashlib.sha256(study.PROTOCOL.read_text("utf-8").encode("utf-8")).hexdigest()
        self.assertEqual(result["protocol_utf8_lf_sha256"], protocol_digest)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(study.prior.src.ARCHIVE.read_bytes()).hexdigest())
        self.assertEqual(len(result["weeks"]), 4)
        self.assertFalse(result["eligible_for_promotion"])
        for scenario in study.SCENARIOS:
            paired = []
            for day, sample in result["weeks"].items():
                week = sample[scenario]
                reserved = quarterly_reference[day]["scenarios"][scenario]["reserved"]
                for key, expected in study.prior.metrics(reserved).items():
                    self.assertEqual(week["reference"][key], expected, (day, scenario, key))
                self.assertEqual(week["cash_net_pl_usd"], 0)
                for name in ("reference", "two_legs"):
                    outcome = week[name]
                    pnl = outcome["liquidation_net_pl_usd"]
                    self.assertAlmostEqual(sum(outcome["net_pl_by_market_usd"].values()), pnl, places=2)
                    self.assertAlmostEqual(outcome["ending_marked_pl_usd"] - outcome["estimated_final_exit_cost_usd"], pnl, places=2)
                    if outcome["abstained"]:
                        self.assertEqual((outcome["turnover_usd"], outcome["mean_position_usd"], pnl), (0, 0, 0))
                paired.append(week["two_legs"]["liquidation_net_pl_usd"] - week["reference"]["liquidation_net_pl_usd"])
            self.assertAlmostEqual(sum(paired) / 4, result["summary"][scenario]["mean_weekly_paired_difference_usd"], places=4)
        self.assertEqual(result["decision_at_conservative_costs"], study.conclusion(result["summary"]["sensitivity_80bp"]))


if __name__ == "__main__":
    unittest.main()
