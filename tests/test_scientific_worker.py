import os
import subprocess
import sys
import unittest

from paper_trading.scientific_worker import ScientificWorker


class ScientificWorkerTests(unittest.TestCase):
    def test_deadline_and_recovery(self):
        worker = ScientificWorker()
        self.addCleanup(worker.close)
        with self.assertRaises(subprocess.TimeoutExpired):
            worker.forecast([sys.executable, "-c", "import time; time.sleep(5)"], os.environ, {}, timeout=.1)
        self.assertIsNone(worker.process)
        command = [sys.executable, "-u", "-c", "import sys;\nfor line in sys.stdin: print(line.strip())"]
        self.assertEqual(worker.forecast(command, os.environ, {"sample": 1}), {"sample": 1})
        original = worker.process.pid
        self.assertEqual(worker.forecast(command, os.environ, {"sample": 2}), {"sample": 2})
        self.assertEqual(worker.process.pid, original)

    def test_crash_does_not_return_previous_response(self):
        worker = ScientificWorker()
        self.addCleanup(worker.close)
        with self.assertRaises(OSError):
            worker.forecast([sys.executable, "-c", "raise SystemExit(2)"], os.environ, {})
        self.assertIsNone(worker.process)
