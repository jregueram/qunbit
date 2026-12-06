import runpy
import tempfile
import unittest
from pathlib import Path


command = runpy.run_path(str(Path(__file__).resolve().parents[1] / "Qunbit.pyw"))["installed_desktop_command"]


class DesktopRegistration(unittest.TestCase):
    def test_release_global_python_registration_and_no_loop(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            installed, release = base / "installed", base / "release"
            pythonw = installed / ".venv/Scripts/pythonw.exe"
            target = installed / "Qunbit.pyw"
            for p in (pythonw, target, installed / "backend/desktop_app.py"):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.touch()
            marker = base / "registered.txt"
            marker.write_text(str(installed), encoding="utf-8-sig")
            args = ["--abrir-panel"]
            self.assertEqual(command(release / "Qunbit.pyw", base / "global/pythonw.exe", marker, args),
                             [str(pythonw), str(target), *args])
            self.assertIsNone(command(target, pythonw, marker, args))
            self.assertEqual(command(target, base / "global/pythonw.exe", marker, args)[0], str(pythonw))
            marker.write_text(str(base / "missing"), encoding="utf-8")
            self.assertIsNone(command(release / "Qunbit.pyw", pythonw, marker, args))
