import math
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from backtesting.walkforward import evaluate, simulate
from engines.quantum.tournament import probabilities, tournament
from learning.lab import snapshot
from learning.online import OnlineModel
from learning.league import league


class OnlineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "research.sqlite"
        self.model = OnlineModel(self.path)

    def test_horizon_replay_restart_and_rollback(self):
        a = ("2024-01-02", 1.0)
        b = ("2024-01-04", 1.02)
        first = self.model.observe_many([a])
        self.assertEqual((first["scored"], first["pending"]["prediction"]), (0, 0.5))
        second = OnlineModel(self.path).observe_many([a, b])
        self.assertEqual((second["mean_brier"], second["scored"]), (0.25, 1))
        self.assertGreater(second["active_model"]["bias"], 0)
        self.assertEqual(OnlineModel(self.path).observe_many([a, b]), second)
        restored = self.model.rollback(0)
        self.assertEqual(restored["active_model"]["bias"], 0.0)
        self.assertEqual(restored["active_model"]["version"], 2)
        self.assertEqual(restored["pending"], second["pending"])
        self.model.observe_many([("2024-01-05", 1.0)])
        with closing(sqlite3.connect(self.path)) as db:
            p, day, brier = db.execute(
                "SELECT prediction,observed_on,brier FROM lab_observation WHERE day=?",
                (b[0],),
            ).fetchone()
        self.assertEqual(day, "2024-01-05")
        self.assertAlmostEqual(brier, p**2)

    def test_conflicts_abort_entire_batch(self):
        self.model.observe_many([("2024-01-02", 1.0)])
        for bad in [("2024-01-02", 1.5), ("2023-12-31", 1.0), ("2024-01-06", math.nan)]:
            with self.assertRaises(ValueError):
                self.model.observe_many([("2024-01-03", 2.0), bad])
            self.assertEqual(self.model.report()["observations"], 1)


class LabTests(unittest.TestCase):
    def test_league_excludes_holdout_from_evolution_and_training(self):
        rows = snapshot()
        original = league(rows)
        changed = league(
            rows[:400] + [(d, 0.8 + 0.002 * i) for i, (d, _) in enumerate(rows[400:])]
        )
        self.assertEqual(original["candidates"], changed["candidates"])
        self.assertEqual(original["weights"], changed["weights"])
        self.assertNotEqual(original["holdout_hold_eur"], changed["holdout_hold_eur"])
        self.assertTrue(any(v != 0 for row in original["weights"] for v in row["q"]))
        self.assertIn(
            original["candidates"][-1]["parent"],
            [r["id"] for r in original["candidates"][:3]],
        )
        self.assertEqual(original["promotion"], "bloqueada")

    def test_qaoa_one_qubit_and_fallback(self):
        # Plus state with a relative -i phase followed by Rx(pi/2) interference.
        probs = probabilities([0, 1], 1, math.pi / 2, math.pi / 4)
        self.assertAlmostEqual(probs[0], 0)
        self.assertAlmostEqual(probs[1], 1)
        result = tournament()
        self.assertEqual(result["classic"]["mask"], 6)
        self.assertGreaterEqual(result["qaoa"]["gap"], 0)
        self.assertLessEqual(result["qaoa"]["p_optimal"], result["qaoa"]["p_feasible"])

        def offline(_):
            raise RuntimeError("offline")

        self.assertEqual(
            tournament(offline)["classic"]["mask"], result["classic"]["mask"]
        )

    def test_fee_and_fill_timing(self):
        constant = simulate([1.0] * 8, 2, [0] * 6, 100, commission=1, friction_bps=0)
        self.assertEqual(
            (constant["fills"], constant["end_chf"], constant["cost_chf"]), (2, 98, 2)
        )
        prices = [1.0, 1.0, 2.0, 2.0, 2.0]
        run = simulate(prices, 2, [1, 1, 1], 100, commission=0, friction_bps=0)
        self.assertEqual(
            run["end_chf"], 100
        )  # Cannot capture the gap that generated the signal.
        self.assertEqual(run["fills"], 2)

    def test_walkforward_trains_strictly_in_past(self):
        rows = snapshot()
        a = evaluate(rows)
        b = evaluate(rows[:300])
        self.assertEqual(len(rows), 511)
        self.assertEqual(
            a["accounts"][0]["walk_forward"][0], b["accounts"][0]["walk_forward"][0]
        )
        for window in a["accounts"][0]["walk_forward"]:
            self.assertLess(window["train_through"], window["test_from"])


if __name__ == "__main__":
    unittest.main()
