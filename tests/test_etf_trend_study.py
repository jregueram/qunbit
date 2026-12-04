import math
import unittest
from datetime import date
from unittest.mock import patch

from market_replay.etf_trend_study import ANCHOR, DAY, WEEK, Wallet, problem, schedule, simulate
from strategies import diversified


class IssuerNavReplay(unittest.TestCase):
    def test_eight_energies_agree_with_production_reference_for_usd_instruments(self):
        samples = [(100 + 2 * t, 135 - t * .3, 104 + 4 * math.sin(t / 4)) for t in range(40)]
        for current in ((0, 0, 0), (0.32, 0.33, 0.35)):
            energies, exact, target, simple = problem(samples, current)
            history = dict(zip(diversified.ASSETS, map(list, zip(*samples))))
            with patch.object(diversified, "LIMITS", (1 / 3,) * 3), patch.object(diversified, "LEGS", (1, 1, 1)):
                ref = diversified.allocation_problem(history, current)
            for a, b in zip(energies, ref["energies"]):
                self.assertAlmostEqual(a, b, places=12)
            self.assertEqual((exact, list(target), list(simple)), (ref["exact_state"], ref["exact_weights"], ref["targets"]))

    def test_cash_limited_partial_two_sided_cost(self):
        w = Wallet()
        w.execute([40, 40, 40], [100, 100, 100], .01)
        expected_qty = 10_000 / (3 * 101)
        for q in w.units:
            self.assertAlmostEqual(q, expected_qty)
        self.assertAlmostEqual(w.cash, 0)
        w.execute([-q for q in w.units], [100, 100, 100], .01)
        self.assertAlmostEqual(w.cash, 10_000 * .99 / 1.01)
        self.assertAlmostEqual(w.fees, 10_000 - w.cash)
        self.assertEqual(w.orders, 6)

    def test_actual_execution_after_seven_days_with_expiry_and_consecutive_history(self):
        sample = {ANCHOR - k * WEEK: (1, 2, 3) for k in range(40)}
        sample[ANCHOR + WEEK + 3 * DAY] = (5, 6, 7)
        fill, history = schedule(sample, ANCHOR, ANCHOR + 12 * DAY)[ANCHOR]
        self.assertEqual(fill, ANCHOR + 10 * DAY)
        self.assertEqual(history[-1], ANCHOR)
        late = {d: p for d, p in sample.items() if d <= ANCHOR}
        late[ANCHOR + 12 * DAY] = (1, 2, 3)
        self.assertFalse(schedule(late, ANCHOR, ANCHOR + 14 * DAY))
        del sample[ANCHOR - 28 * WEEK]
        self.assertFalse(schedule(sample, ANCHOR, ANCHOR + 12 * DAY))

    def test_future_shock_cannot_change_exact_circuit_past_or_decision_date(self):
        marks = {ANCHOR - i * WEEK: (100 - i * .2, 60 + i * .1, 50.0) for i in range(-10, 40)}
        end = ANCHOR + 10 * WEEK
        _, before = simulate(marks, ANCHOR, end, .006, "exact")
        for d in marks:
            if d > ANCHOR:
                marks[d] = tuple(x * .5 for x in marks[d])
        _, after = simulate(marks, ANCHOR, end, .006, "exact")
        self.assertEqual(before[0], after[0])
        self.assertGreaterEqual(date.fromisoformat(before[0]["execution"]) - ANCHOR, WEEK)
