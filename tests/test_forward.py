from datetime import datetime
from pathlib import Path
import tempfile
import unittest

from paper_trading.forward import Forward


class ForwardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.stream = Forward(Path(temp.name) / "forward.sqlite")

    def capture(self, day, value, at):
        raw = f"FREQ,CURRENCY,CURRENCY_DENOM,TIME_PERIOD,OBS_VALUE\nD,CHF,EUR,{day},{value}\n".encode()
        now = datetime.fromisoformat(at + "+00:00")
        return self.stream.capture(raw, now, clock=lambda: now)

    def test_prepublished_forecast_and_next_observation(self):
        self.assertEqual(
            self.capture("2026-12-02", ".9223", "2026-12-03T00:00"), "prediction"
        )
        pending = self.stream.status()["pending"]
        self.assertEqual(
            (pending["probability"], pending["target"]), (0.5, "2026-12-03")
        )
        self.assertEqual(
            self.capture("2026-12-02", ".92230", "2026-12-03T01:00"), "duplicate"
        )
        self.assertEqual(self.stream.status()["pending"], pending)
        self.capture("2026-12-03", ".9240", "2026-12-03T17:00")
        state = Forward(self.stream.path).status()
        self.assertEqual(state["counts"], {"scored": 1, "pending": 1})
        self.assertEqual(state["mean_brier"], 0.25)
        self.assertAlmostEqual(state["pending"]["probability"], 2 / 3)

    def test_revision_invalidates_label_and_origin(self):
        self.capture("2026-12-02", ".9", "2026-12-02T18:00")
        self.capture("2026-12-03", "1.0", "2026-12-03T18:00")
        self.assertEqual(
            self.capture("2026-12-03", ".8", "2026-12-03T19:00"), "revision"
        )
        self.assertEqual(self.stream.status()["counts"], {"revised": 2})
        self.assertIsNone(self.stream.status()["mean_brier"])
        self.capture("2026-12-04", ".85", "2026-12-04T17:00")
        self.assertEqual(self.stream.status()["pending"]["trained_on"], 0)

    def test_missing_target_and_late_forecast(self):
        self.capture("2026-12-02", ".9", "2026-12-02T18:00")
        self.capture("2026-12-04", "1.0", "2026-12-04T18:00")
        self.assertEqual(self.stream.status()["counts"], {"gap": 1, "pending": 1})
        self.assertEqual(self.stream.status()["pending"]["target"], "2026-12-07")
        self.assertEqual(
            self.capture("2026-12-07", "1.1", "2026-12-08T09:00"), "reference_only"
        )
        self.assertEqual(self.stream.status()["counts"], {"gap": 1, "scored": 1})
        with self.assertRaisesRegex(ValueError, "fuera de orden"):
            self.capture("2026-12-02", "1.06", "2026-12-09T18:00")

    def test_reject_future_observation_date(self):
        with self.assertRaises(ValueError):
            self.capture("2026-12-04", ".9", "2026-12-03T18:00")
        self.assertIsNone(self.stream.status()["latest_capture"])
