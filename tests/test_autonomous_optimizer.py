import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from learning import autonomous_optimizer as optimizer


class OptimizerSchedulingTests(unittest.TestCase):
    def test_restart_skips_completed_slot_and_next_slot_runs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for now, expected in [(1800, "completed"), (1801, "already_completed"), (3600, "completed")]:
                self.assertEqual(optimizer.cycle(root, root, lambda: now), expected)
            state = optimizer.status(root)
            self.assertEqual(state["phase"], "INACTIVO")
            self.assertEqual(len(state["history"]), 2)
            self.assertEqual(state["report"]["financial"]["status"], "missing")

    def test_failed_slot_retries(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch.object(optimizer, "hardware", side_effect=ValueError("test")):
                with self.assertRaises(ValueError):
                    optimizer.cycle(root, root, lambda: 1800)
            self.assertEqual(optimizer.status(root)["phase"], "ERROR")
            self.assertEqual(optimizer.cycle(root, root, lambda: 1810), "completed")
