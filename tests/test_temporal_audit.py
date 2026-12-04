"""Independent invariance test using a changed future on two new isolated databases."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from backtesting.walkforward import evaluate
from learning.lab import snapshot
from learning.online import OnlineModel


class TemporalAudit(unittest.TestCase):
    def test_future_changes_leave_prior_published_predictions_and_choices_invariant(
        self,
    ):
        baseline = snapshot()
        pivot = 350
        altered = baseline[:pivot] + [
            (day, price * (1.20 if i % 2 == 0 else 0.8))
            for i, (day, price) in enumerate(baseline[pivot:])
        ]

        def prefix(dataset, path):
            OnlineModel(path).observe_many(dataset)
            with closing(sqlite3.connect(path)) as db:
                # The last prediction in the prefix still has unknown outcome at creation.
                predictions = db.execute(
                    "SELECT day,version,prediction FROM lab_observation WHERE day <= ? ORDER BY day",
                    (baseline[pivot - 1][0],),
                ).fetchall()
            splits = evaluate(dataset)["accounts"][0]["walk_forward"]
            return predictions, [
                s for s in splits if s["train_through"] <= baseline[pivot - 1][0]
            ]

        with tempfile.TemporaryDirectory() as root:
            original = prefix(baseline, Path(root) / "baseline.sqlite")
            changed = prefix(altered, Path(root) / "altered.sqlite")
        self.assertEqual(len(original[0]), pivot)
        self.assertGreater(len(original[1]), 1)
        self.assertEqual(original, changed)
