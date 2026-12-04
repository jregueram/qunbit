import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import quantum_observer


class ObserverLifecycle(unittest.TestCase):
    def test_only_hp_wallet_starts_a_worker_and_only_its_handle_is_stopped(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("backend.quantum_observer.subprocess.Popen") as popen,
        ):
            authority = Path(tmp) / "authority"
            self.assertIsNone(quantum_observer.start(Path(tmp) / "another", authority))
            popen.assert_not_called()
            child = quantum_observer.start(authority, authority)
            self.assertEqual(
                popen.call_args.args[0][1:],
                [
                    "-m",
                    "engines.quantum.free_pool",
                    "--data",
                    str(authority),
                    "--watch",
                ],
            )
            child.poll.return_value = None
            quantum_observer.stop(child)
            child.terminate.assert_called_once()
            child.wait.assert_called_once()
            child.poll.return_value = 0
            quantum_observer.stop(child)
            child.terminate.assert_called_once()

    def test_observer_start_failure_leaves_the_server_available(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("backend.quantum_observer.subprocess.Popen", side_effect=OSError),
        ):
            root = Path(tmp)
            with self.assertLogs("backend.quantum_observer", level="WARNING"):
                self.assertIsNone(quantum_observer.start(root, root))
            self.assertEqual(quantum_observer.summary(root)["providers"], [])

    def test_selects_provider_interpreter_when_installed(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("backend.quantum_observer.subprocess.Popen") as popen,
        ):
            root = Path(tmp)
            installed = root / ".tools" / "qpu-proveedores" / "Scripts" / "python.exe"
            with patch.object(quantum_observer, "ROOT", root):
                quantum_observer.start(root, root)
                self.assertEqual(popen.call_args.args[0][0], sys.executable)
                installed.parent.mkdir(parents=True)
                installed.touch()
                quantum_observer.start(root, root)
                self.assertEqual(popen.call_args.args[0][0], str(installed))
