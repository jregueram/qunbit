from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest

from infrastructure.jobs import JobQueue, LEASE_SECONDS


class JobsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "jobs.sqlite3"
        self.now = 1000.0
        self.queue = JobQueue(self.path, clock=lambda: self.now)

    def test_allowed_types_budgets_idempotence_and_restart(self):
        q = self.queue
        job = q.enqueue("one", "strategy", {"rule": "momentum 5"})
        self.assertEqual(
            job,
            q.enqueue(
                "one", "strategy", {"rule": {"strategy": "momentum", "window": 5}}
            ),
        )
        with self.assertRaisesRegex(ValueError, "Conflicto"):
            q.enqueue("one", "strategy", {"rule": "ema 5"})
        with self.assertRaises(ValueError):
            q.enqueue("external", "shell", {"command": "external"})
        with self.assertRaises(ValueError):
            q.enqueue("paid", "margin", {}, budget_chf=1)
        with self.assertRaises(ValueError):
            q.enqueue("config", "route", {"url": "https://example.test"})
        self.assertEqual(JobQueue(self.path, clock=lambda: self.now).get("one"), job)

    def test_racing_claims_after_lost_worker_and_fencing(self):
        q = self.queue
        q.enqueue("first", "margin", {})
        q.enqueue("second", "route", {})
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: q.claim(), range(8)))
        (first,) = [c for c in results if c]
        self.assertEqual(first["id"], "first")
        self.now += LEASE_SECONDS
        next_claim = q.claim()
        self.assertEqual(next_claim["id"], "first")
        self.assertNotEqual(first["token"], next_claim["token"])
        self.assertFalse(q.finish(first, result={"stale": True}))
        self.assertTrue(q.finish(next_claim, result={"new": True}))
        self.assertEqual(q.get("first")["result"], {"new": True})

    def test_ttl_and_attempt_ceiling(self):
        q = self.queue
        q.enqueue("short", "quantum", {}, ttl=3)
        claim = q.claim()
        self.now += 3
        self.assertFalse(q.finish(claim, result={"late": 1}))
        self.assertEqual(q.get("short")["status"], "expired")
        q.enqueue("fail", "route", {}, max_attempts=2)
        self.assertTrue(q.finish(q.claim(), error="transient"))
        self.assertIsNone(q.claim())
        self.now += 1
        self.assertEqual(q.claim()["id"], "fail")
        self.now += LEASE_SECONDS
        self.assertIsNone(q.claim())
        self.assertEqual(q.get("fail")["status"], "failed")

    def test_real_worker_result_is_persistent(self):
        q = JobQueue(self.path)
        q.enqueue("route-job", "route", {})
        self.assertEqual(
            q.work(), {"id": "route-job", "accepted": True, "status": "done"}
        )
        stored = q.get("route-job")
        self.assertEqual(
            stored["result"]["observations"]["arrival"]["route"]["chosen"], "Paper B"
        )
        self.assertEqual((stored["attempts"], stored["budget_chf"]), (1, 0))
        self.assertEqual(q.work(), {"status": "idle"})
