import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from engines.quantum.belenos_receipt import JOB_FILE, observe


class BelenosReceiptTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.job = "c449929c-9052-4695-89a8-47d364ea5932"
        (self.directory / JOB_FILE).write_text(json.dumps({"job_id": self.job, "backend": "qpu:belenos"}))
        self.base = dict(shots=0)

    def test_waiting_does_not_read_results(self):
        fetch = Mock(return_value={"status": "waiting"})
        result = observe(self.directory, self.base, 1, fetch=fetch)
        self.assertEqual(result["shots"], 0)
        fetch.assert_called_once_with("status", self.job)

    def test_receipt_is_reused_and_tie_is_reported(self):
        fetch = Mock(side_effect=[{"status": "completed"}, {"job_id": self.job, "results": "encoded"}])
        decode = Mock(return_value={"detected": 4, "counts": {"010": 2, "000": 2}})
        row = observe(self.directory, self.base, 2, fetch, decode)
        repeated = observe(self.directory, self.base, 3, fetch, decode)
        self.assertEqual(row, repeated)
        self.assertEqual((row["shots"], fetch.call_count, decode.call_count), (4, 2, 1))
        self.assertIn("000, 010", row["reason"])

    def test_wrong_job_is_rejected(self):
        fetch = Mock(side_effect=[{"status": "completed"}, {"job_id": "otro", "results": "encoded"}])
        with self.assertRaises(ValueError):
            observe(self.directory, self.base, 1, fetch=fetch)
