import unittest
from unittest.mock import patch, Mock
from pathlib import Path
from learning.continuous import ContinuousLearning


class ContinuousEvidence(unittest.TestCase):
    def test_idle_unchanged_input_and_next_receipt(self):
        worker=ContinuousLearning(Path("."))
        worker.inputs=Mock(side_effect=[("first",),("first",),("new receipt",)])
        worker.stop.wait=lambda seconds: worker.stop.set() if worker.inputs.call_count==3 else None
        with patch("learning.autonomous_optimizer.cycle") as cycle:
            worker.run()
        self.assertEqual(cycle.call_count,2)
        self.assertTrue(all(c.kwargs["continuous"] for c in cycle.call_args_list))
