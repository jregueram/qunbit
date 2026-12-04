import gzip
import json
import unittest

from market_replay import diversified_robustness as r


class RobustnessStudies(unittest.TestCase):
    def test_calendar_requires_seven_traded_days_on_kraken_boundaries(self):
        begin = r.START_FETCH
        candles = []
        for day in range(14):
            t = begin + day * r.DAY
            candles.append(
                [
                    1000 * t,
                    100 + day,
                    105 + day,
                    99 + day,
                    101 + day,
                    50,
                    1000 * (t + r.DAY) - 1,
                    0,
                    5,
                ]
            )
        self.assertEqual(r.weekly(candles)[begin], (100, 107, 350))
        candles[8][8] = 0
        self.assertNotIn(begin + r.WEEK, r.weekly(candles))

    def test_paired_bootstrap_and_no_exposure_reassignment(self):
        eq = [1000 * (1.001**i) for i in range(50)]
        result = r.bootstrap(eq, eq)
        self.assertEqual(result["percentile_95_pct"], [0, 0])
        win = r.bootstrap(eq, [1000] * len(eq))
        self.assertGreater(win["percentile_95_pct"][0], 0)
        history = {a: [100 + i for i in range(40)] for a in r.ASSETS}
        for policy in ("exact", "passive"):
            weights = r.target(history, [0] * 3, 2, policy, (2, 2, 2))
            self.assertEqual(weights[2], 0)
            self.assertLessEqual(sum(weights), 0.2)

    def test_frozen_complete_and_matched_venues_replay(self):
        blob = json.loads(gzip.decompress(r.ARCHIVE.read_bytes()))
        replay = r.study(blob)
        reported = json.loads(r.REPORT.read_bytes())
        self.assertEqual(json.loads(json.dumps(replay)), reported)
        original = json.loads(r.original.REPORT.read_bytes())
        for bp in ("60", "100"):
            for name, prior in (("exact", "classical_exact"), ("passive", "passive")):
                complete = reported["kraken"]["cases"]["full"][bp][name]
                self.assertAlmostEqual(
                    complete["pnl_chf"],
                    original["scenarios"][bp][prior]["net_chf"],
                    places=2,
                )
        other = reported["binance_kraken_fx"]
        self.assertEqual(
            other["first_decision"], reported["kraken_matched"]["first_decision"]
        )
        self.assertEqual(other["weeks"], reported["kraken_matched"]["weeks"])
        for variants in other["cases"].values():
            for run in variants.values():
                for p in ("exact", "passive"):
                    self.assertLessEqual(
                        run[p]["max_combined_previous_fx_volume_pct"], 1
                    )

    def test_intermediate_fx_is_shared_and_changes_chf_price(self):
        start = r.START_FETCH + r.WINDOW * r.WEEK
        timeline = [start + i * r.WEEK for i in range(-40, 4)]
        crypto = [{t: (100.0, 100.0, 1e8) for t in timeline} for _ in range(3)]
        fx = {t: (0.8, 0.8, 1e8) for t in timeline}
        fx[start] = (0.8, 0.8, 1000.0)
        tape = crypto, fx, (2, 2, 2)
        self.assertEqual(r.price(tape, start, 1), [80] * 3)
        out, _ = r.run_portfolio(tape, timeline[-4:], None, "passive", 0.006)
        self.assertGreater(out["max_combined_previous_fx_volume_pct"], 0.9999)
        self.assertLessEqual(out["max_combined_previous_fx_volume_pct"], 1)
        self.assertEqual(
            out["orders"], 2
        )  # Only the first buy can consume the shared capacity.
