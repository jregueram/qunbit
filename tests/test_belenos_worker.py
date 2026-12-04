import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

from engines.quantum.belenos_live import connect, publish_opportunity
from engines.quantum.belenos_worker import BACKEND, LIMIT, tick
from engines.quantum.physical import digest

JOB = "66c1554f-c960-4a0d-9a9a-ee3fba602314"


class BelenosWorkerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.at = 100
        self.base = {
            "provider": "Quandela Cloud",
            "backend": BACKEND,
            "platform_status": "available",
            "shots": 0,
        }
        self.spec = {
            "energies": [0, 0.2, 0.4, 0.6],
            "probabilities": [1.0, 0, 0, 0],
            "targets_pct": [0, 4, 8, 12],
        }
        self.key = digest(["BTC", "buy", self.spec])
        self.offer = lambda: publish_opportunity(
            self.directory,
            self.key,
            "BTC",
            "buy",
            100,
            405,
            self.spec,
            edge=0.1,
            cost=0.01,
        )
        self.compile = Mock(
            side_effect=lambda req: (
                {"counts": {"00": 512}, "detected": 512}
                if "result" in req
                else {"compiled": True}
            )
        )
        self.send = Mock(return_value=JOB)
        self.budget = Mock(return_value=True)
        self.fetch = Mock(
            side_effect=lambda part, job: (
                {"status": "completed"}
                if part == "status"
                else {"job_id": JOB, "results": "physical", "shots": 512}
            )
        )

    def tick(self):
        return tick(
            self.directory,
            self.base,
            lambda: self.at,
            compile_sdk=self.compile,
            send=self.send,
            fetch=self.fetch,
            budget=self.budget,
        )

    def test_receipt_persisted_after_restart_and_not_sent_twice(self):
        self.offer()
        result = self.tick()
        self.assertEqual(result["job_id"], JOB)
        self.budget.assert_called_once_with(self.directory, self.key, LIMIT)
        self.at = 150
        self.assertEqual(self.tick()["target_pct"], 0)
        self.assertTrue(self.tick()["accepted"])
        self.assertEqual(self.send.call_count, 1)
        with closing(connect(self.directory)) as db:
            row = db.execute("SELECT * FROM results").fetchone()
        self.assertEqual(
            (row["side"], row["instrument"], row["received"]), ("buy", "BTC", 150)
        )
        self.assertEqual(json.loads(row["counts"]), {"00": 512})

    def test_insufficient_credit_never_sends(self):
        self.offer()
        self.budget.return_value = False
        self.assertEqual(self.tick()["state"], "Cuota gratuita sin reserva")
        self.send.assert_not_called()

    def test_ambiguous_submission_and_expired_receipt(self):
        self.offer()
        self.send.side_effect = TimeoutError()
        self.assertIn("conciliación", self.tick()["state"])
        self.assertIn("conciliación", self.tick()["state"])
        self.assertEqual(self.send.call_count, 1)
        with closing(connect(self.directory)) as db, db:
            db.execute("UPDATE submissions SET state='pending',job_id=?", (JOB,))
        self.at = 410
        received = self.tick()
        self.assertFalse(received["accepted"])
        self.assertIn("fuera de plazo", received["state"])

    def test_short_deadline_and_flat_predictions_consume_no_time(self):
        self.offer()
        self.at = 400
        self.tick()
        self.at = 101
        with closing(connect(self.directory)) as db, db:
            db.execute(
                "UPDATE opportunities SET spec=?",
                (json.dumps(dict(self.spec, probabilities=[0.25] * 4)),),
            )
        self.tick()
        self.budget.assert_not_called()
        self.send.assert_not_called()

    def test_second_opportunity_backoff_and_rolling_cap(self):
        self.offer()
        self.tick()
        self.tick()
        self.at = 220
        key = digest(["ETH", "buy", self.spec])
        publish_opportunity(self.directory, key, "ETH", "buy", self.at, 900, self.spec)
        self.tick()
        self.assertEqual(self.send.call_count, 1)
        self.at = 410
        second = "2c653b27-2506-4053-a2a1-e5950d425538"
        self.send.return_value = second
        self.assertEqual(self.tick()["job_id"], second)
        self.fetch.side_effect = lambda part, job: {"status": "failed"}
        self.tick()
        self.at = 800
        key = digest(["USD", "buy", self.spec])
        publish_opportunity(self.directory, key, "USD", "buy", self.at, 1100, self.spec)
        self.tick()
        self.assertEqual(self.send.call_count, 2)

    def test_loss_robust_measurement_uses_detected_and_provider_counts(self):
        from engines.quantum.belenos_live import physical_quality

        tested = physical_quality(self.spec, {"00": 509}, 512)
        self.assertTrue(tested["accepted"])
        self.assertEqual(
            (tested["detected"], tested["provider_shots"], tested["missing"]),
            (509, 512, 3),
        )
        self.assertFalse(physical_quality(self.spec, {"00": 509}, 509)["accepted"])
        ambiguous = physical_quality(self.spec, {"00": 255, "01": 254}, 512)
        self.assertFalse(ambiguous["accepted"])
        self.assertEqual(ambiguous["reason"], "mode_unresolved")
        losses = physical_quality(self.spec, {"00": 260}, 512)
        self.assertFalse(losses["accepted"])
        self.assertEqual(losses["reason"], "loss_sensitive_readout")
