from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import time
import unittest
from unittest.mock import patch

from engines.inference import resource_manager as rm
from engines.inference import router

class LegacySharesSlot(unittest.TestCase):
    def test_legacy_process_never_starts_when_local_model_is_busy(self):
        with TemporaryDirectory() as tmp,patch.object(rm,"LOCKFILE",Path(tmp)/"turn"),rm.compute_slot(1):
            with patch("subprocess.run",side_effect=AssertionError("simultaneous inference")):
                with self.assertRaises(rm.ComputeBusy):
                    rm.run_legacy_inference(["unused"],timeout=.02)
            local=Path(tmp)/"test.gguf"
            local.touch()
            out=router.classify([.1],local_model=local)
            self.assertEqual((out["engine"],out["regime"]),("deterministic","up"))
    def test_free_resource_runs_once_with_remaining_budget(self):
        with TemporaryDirectory() as tmp,patch.object(rm,"LOCKFILE",Path(tmp)/"turn"):
            x=subprocess.CompletedProcess(["fixture"],0)
            with patch("subprocess.run",return_value=x) as call:
                self.assertIs(rm.run_legacy_inference(["fixture"],timeout=1,check=True),x)
                self.assertEqual(call.call_count,1)
                self.assertLessEqual(call.call_args.kwargs["timeout"],1)
                self.assertGreater(call.call_args.kwargs["timeout"],0)
