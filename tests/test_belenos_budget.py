import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from engines.quantum import belenos_budget as budget


class BudgetTest(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.root = Path(area.name)
        private = self.root / "qpu-multiproveedor"
        private.mkdir()
        self.proof = private / "belenos-explorer.json"
        self.proof.write_text(json.dumps({
            "period": datetime.now(timezone.utc).strftime("%Y-%m"),
            "plan": "Explorer", "free_seconds": 600,
            "token_sha256": hashlib.sha256(b"test-token").hexdigest(),
        }))

    @patch.dict("os.environ", QUNBIT_QUANDELA_TOKEN="test-token")
    @patch.object(budget, "_account_seconds", return_value=480)
    def test_duplicates_and_other_process_reservations(self, usage):
        self.assertTrue(budget.can_reserve(self.root, 35))
        self.assertFalse((self.proof.parent / "belenos-budget.sqlite3").exists())
        self.assertTrue(budget.reserve(self.root, "one", 35))
        self.assertFalse(budget.can_reserve(self.root, 35))
        self.assertFalse(budget.reserve(self.root, "one", 35))
        self.assertFalse(budget.reserve(self.root, "two", 35))

    @patch.dict("os.environ", QUNBIT_QUANDELA_TOKEN="different-account")
    @patch.object(budget, "_account_seconds")
    def test_other_token_cannot_use_proof(self, usage):
        self.assertFalse(budget.reserve(self.root, "one", 35))
        usage.assert_not_called()

    @patch.dict("os.environ", QUNBIT_QUANDELA_TOKEN="test-token")
    @patch.object(budget, "_account_seconds", side_effect=ValueError("incomplete"))
    def test_unverified_consumption(self, usage):
        self.assertFalse(budget.reserve(self.root, "one", 35))
