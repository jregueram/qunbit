import gzip
import importlib.util
import json
import math
from fractions import Fraction
from itertools import combinations
from statistics import covariance, variance
import unittest

from market_replay import covariance_study as research
from market_replay import diversified_robustness as ledger
from strategies.diversified import ASSETS, LEGS, WEEK, WINDOW, allocation_problem


class WeeklyCovarianceStudy(unittest.TestCase):
    def test_oracle_and_units(self):
        # Integer fourth moments and exact rational arithmetic supply an independent oracle.
        data = [[0, 0, 0], [10, 0, 1], [20, -2, 0], [2, 0, 1],
                [-3, 1, 0], [-14, -1, 1], [-18, 2, 0], [-3, 2, -1]]
        n, p = len(data), 3
        means = [Fraction(sum(col), n) for col in zip(*data)]
        x = [[v-m for v, m in zip(row, means)] for row in data]
        ml = [[sum(row[i]*row[j] for row in x)/n for j in range(p)] for i in range(p)]
        target = sum(ml[i][i] for i in range(p))/p
        beta = (sum(sum(t*t for t in row)**2 for row in x)/n
                - sum(v*v for row in ml for v in row))/n
        delta = sum((ml[i][j] - (target if i == j else 0))**2 for i in range(p) for j in range(p))
        alpha = min(1.0, beta / delta)
        self.assertTrue(0 < alpha < 1)
        shifted = [[v+t for v, t in zip(row, [11,-7,45])] for row in data]
        sample, shrunk, observed = research.estimate(shifted)
        cols = list(zip(*data))
        for i in range(p):
            for j in range(p):
                expected = ((1-alpha)*ml[i][j] + alpha*(target if i == j else 0))*n/(n-1)
                self.assertAlmostEqual(sample[i][j], covariance(cols[i], cols[j]))
                self.assertAlmostEqual(shrunk[i][j], float(expected))
        self.assertAlmostEqual(observed, alpha)

    def test_zero_rank_deficiency_and_invalid_samples(self):
        s, c, a = research.estimate([[2, 3], [2, 3], [2, 3]])
        self.assertEqual((s, c, a), ([[0, 0], [0, 0]], [[0, 0], [0, 0]], 0))
        s, c, a = research.estimate([[0, 0, 0], [1, 2, 3], [2, 4, 6], [3, 6, 9]])
        for m in (s, c):
            # A real symmetric 3x3 matrix is PSD iff every principal minor is nonnegative.
            self.assertTrue(all(m[i][j] == m[j][i] for i,j in combinations(range(3), 2)))
            self.assertTrue(all(m[i][i] >= 0 for i in range(3)))
            self.assertTrue(all(m[i][i]*m[j][j] - m[i][j]**2 >= -1e-12 for i,j in combinations(range(3), 2)))
            (a1,b,c1), (_,d,e), (_,_,f) = m
            self.assertGreaterEqual(a1*d*f + 2*b*c1*e - a1*e*e - d*c1*c1 - f*b*b, -1e-12)
        self.assertTrue(0 <= a <= 1)
        for bad in ([], [[1]], [[1, 2], [1]], [[2], [math.nan]]):
            with self.assertRaises(ValueError):
                research.estimate(bad)

    def test_changed_objective_has_only_the_variance_difference(self):
        history = {a: [100*math.exp(.004*t + .02*math.sin(t/(i+1))) for t in range(WINDOW)]
                   for i, a in enumerate(ASSETS)}
        problem = allocation_problem(history, [.01, .02, .10])
        states = problem["weights_by_state"]
        differences, _ = research.risk_deltas(history, states)
        observations = list(zip(*[[math.log(b/a) for a,b in zip(prices, prices[1:])]
                                  for prices in history.values()]))
        _, matrix, _ = research.estimate(observations)
        for w, delta in zip(states, differences):
            sample = variance(sum(a*b for a,b in zip(row, w)) for row in observations)
            product = sum(w[i] * w[j] * matrix[i][j] for i in range(3) for j in range(3))
            self.assertAlmostEqual(6 * sample + delta, 6 * product)
        self.assertEqual(differences[0], 0)

    def test_decision_cannot_see_its_own_week(self):
        tape = []
        for i in range(3):
            tape.append({k*WEEK: (100 + i + k, 100 + i + k, 1_000_000) for k in range(WINDOW+6)})
        fx = {k*WEEK: (1, 1, 1_000_000) for k in range(WINDOW+6)}
        first = WINDOW * WEEK
        seen = []

        def capture(history, states):
            seen.append(tuple(history[ASSETS[0]]))
            return research.risk_deltas(history, states)[0]

        times = [first + k*WEEK for k in range(6)]
        for shock in (140, 123456):
            tape[0][first] = (140, shock, 1_000_000)
            ledger.run_portfolio((tape, fx, LEGS), times, None, "exact", .006, risk_adjustment=capture)
        self.assertEqual(seen[0], seen[2])
        self.assertEqual(seen[0][-1], 139)
        self.assertNotEqual(seen[1], seen[3])

    def test_confidence_control_preserves_existing_interval(self):
        a = [1000 + k + (k % 17) for k in range(100)]
        b = [1000] * len(a)
        original = ledger.bootstrap(a, b)
        adjusted = ledger.bootstrap(a, b, comparisons=2)
        self.assertEqual(original, {k: adjusted[k] for k in original})
        lo, hi = original["percentile_95_pct"]
        lower, upper = adjusted["percentile_family95_pct"]
        self.assertLessEqual(lower, lo)
        self.assertGreaterEqual(upper, hi)

    @unittest.skipUnless(importlib.util.find_spec("sklearn"), "Referencia opcional en el entorno de investigación")
    def test_sklearn_on_all_archived_windows(self):
        import numpy as np
        from sklearn.covariance import ledoit_wolf

        source = research.source
        kraken, _ = source.load_prices(json.loads(gzip.decompress(source.ARCHIVE.read_bytes())))
        reference = ([kraken[name] for name in source.PAIRS[:3]], kraken["USDCHF"], LEGS)
        binance = ledger.public_tape(json.loads(gzip.decompress(ledger.ARCHIVE.read_bytes())))
        checked = 0
        for tape in (reference, binance):
            for t in ledger.period(binance)[::4]:
                prices = np.array([ledger.price(tape, t-k*WEEK, 1) for k in range(WINDOW, 0, -1)])
                x = np.log(prices[1:]/prices[:-1])
                _, cov, alpha = research.estimate(x.tolist())
                reference_cov, reference_alpha = ledoit_wolf(x)
                np.testing.assert_allclose(cov, reference_cov*len(x)/(len(x)-1), atol=1e-12, rtol=0)
                self.assertAlmostEqual(alpha, reference_alpha, places=12)
                checked += 1
        self.assertEqual(checked, 144)


if __name__ == "__main__":
    unittest.main()
