import gzip
import json
import math
import unittest
from statistics import linear_regression

from market_replay import residual_momentum as experiment


class ResidualMomentum(unittest.TestCase):
    def test_out_of_fit_score_removes_known_beta_and_drift(self):
        btc = [0.02, -0.02] * 13 + [0.05] * 4
        series = [0.01 + 2 * r for r in btc]
        self.assertAlmostEqual(experiment.scores(btc, series)[0], 0.44)
        self.assertAlmostEqual(experiment.scores(btc, series)[1], 0.0)
        series[-1] += 0.15
        self.assertAlmostEqual(experiment.scores(btc, series)[1], 0.15)
        with self.assertRaises(ValueError):
            experiment.scores([0.01] * 30, series)

    def test_score_ignores_full_week_between_signal_and_execution(self):
        tape = experiment.unpack(
            json.loads(gzip.decompress(experiment.ARCHIVE.read_bytes()))
        )
        t = experiment.START
        original = experiment.ranked(tape, t)
        for series in tape.values():
            for at in series:
                if at >= t - experiment.WEEK:
                    series[at] = (1e7, 1e-10, 0)
        self.assertEqual(original, experiment.ranked(tape, t))

    def test_two_leg_costs_and_cash_back_to_zero_inventory(self):
        t = experiment.START
        a = experiment.ALTS[0]
        tape = {
            s: {k: (10.0, 10.0, 1e9) for k in (t - experiment.WEEK, t)}
            for s in experiment.ALTS
        }
        tape["FX"] = {k: (0.8, 0.8, 1e9) for k in (t - experiment.WEEK, t)}
        units = dict.fromkeys(experiment.ALTS, 0.0)
        sizes = dict.fromkeys(experiment.ALTS, 0.0)
        sizes[a] = 100
        cash, buys = experiment.execute(tape, t, units, 10000.0, sizes, 0.01)
        self.assertAlmostEqual(cash, 10000 - 800 * 1.0201)
        sizes[a] = -100
        cash, sells = experiment.execute(tape, t, units, cash, sizes, 0.01)
        self.assertAlmostEqual(cash, 9968.0)
        self.assertEqual(sum(units.values()), 0)
        self.assertAlmostEqual(buys[0][3] + sells[0][3], 32.0)

    def test_competing_orders_use_one_fx_budget_and_respect_asset_cap(self):
        t = experiment.START
        tape = {
            s: {k: (1.0, 1.0, 1e9) for k in (t - experiment.WEEK, t)}
            for s in experiment.ALTS
        }
        tape["FX"] = {k: (1.0, 1.0, 150000.0) for k in (t - experiment.WEEK, t)}
        units = dict.fromkeys(experiment.ALTS, 0.0)
        cash, _ = experiment.execute(
            tape, t, units, 10000.0, dict.fromkeys(experiment.ALTS, 1e8), 0.01
        )
        self.assertAlmostEqual(units[experiment.ALTS[0]], 1000)
        self.assertAlmostEqual(math.fsum(units.values()) * 1.01, 1500)
        self.assertAlmostEqual(cash, 10000 - 1500 * 1.01)

    def test_frozen_inputs_and_complete_development_receipt(self):
        blob = json.loads(gzip.decompress(experiment.ARCHIVE.read_bytes()))
        receipt = json.loads(experiment.REPORT.read_text("utf-8"))
        self.assertEqual(receipt, experiment.study(blob))
        blob["markets"]["FX"]["liquidation_open"][1] = "0.001"
        with self.assertRaises(ValueError):
            experiment.unpack(blob)

    def test_each_archived_selection_matches_independent_regression(self):
        blob = json.loads(gzip.decompress(experiment.ARCHIVE.read_bytes()))
        tape = experiment.unpack(blob)
        for at in range(experiment.START, experiment.END, 4 * experiment.WEEK):
            returns = {}
            for symbol in [*experiment.ALTS, "BTC"]:
                returns[symbol] = [
                    math.log(tape[symbol][at - k * experiment.WEEK][1])
                    - math.log(tape[symbol][at - (k + 1) * experiment.WEEK][1])
                    for k in range(31, 1, -1)
                ]
            market = returns["BTC"]
            independently_ranked = {}
            for asset in experiment.ALTS:
                values = returns[asset]
                fit = linear_regression(market[:-4], values[:-4])
                independently_ranked[asset] = sum(
                    y - fit.slope * x - fit.intercept
                    for x, y in zip(market[-4:], values[-4:], strict=True)
                )
            expected = sorted(
                experiment.ALTS, key=lambda a: (-independently_ranked[a], a)
            )[:2]
            self.assertEqual(expected, experiment.ranked(tape, at)["residual"])
