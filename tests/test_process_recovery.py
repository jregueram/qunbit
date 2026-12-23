"""Tras caída del servidor, recuperar la misma cuenta y respetar la parada persistida."""

import os
from pathlib import Path
import tempfile
import subprocess
import sys
import sysconfig
import time
import socket
import unittest
from urllib.request import urlopen
from urllib.error import HTTPError
from agents.registry import Registry
from paper_trading.v2_engine import Engine


class Restart(unittest.TestCase):
    def test_abrupt_exit_keeps_kill_switch_and_single_authority(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            engine = Engine(directory, Registry(directory / "agents.sqlite3"))
            engine.halt()
            env = {
                **os.environ,
                "QUNBIT_PUBLIC_ORIGIN": f"http://127.0.0.1:{port}",
                "QUNBIT_MODE": "paper",
                "INVEST_MODE": "paper",
                "PYTHONIOENCODING": "utf-8",
            }
            cmd = [
                # The Windows venv launcher spawns a second process. Killing the
                # launcher alone leaves the test server holding its authority lock.
                sys._base_executable if os.name=="nt" else sys.executable,
                "-m",
                "backend.server",
                "--data",
                tmp,
                "--port",
                str(port),
            ]
            if os.name=="nt":
                env["PYTHONPATH"]=os.pathsep.join(filter(None,(sysconfig.get_path("purelib"),env.get("PYTHONPATH"))))
            for attempt in range(2):
                proc = subprocess.Popen(
                    cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
                try:
                    deadline = time.monotonic() + 12
                    while time.monotonic() < deadline and proc.poll() is None:
                        try:
                            with urlopen(
                                env["QUNBIT_PUBLIC_ORIGIN"] + "/api/config", timeout=1
                            ) as r:
                                if r.status == 200:
                                    break
                        except OSError:
                            time.sleep(0.08)
                    else:
                        self.fail("Servidor sin respuesta")
                    self.assertTrue(engine.state()["halted"])
                    with self.assertRaises(HTTPError) as err:
                        urlopen(env["QUNBIT_PUBLIC_ORIGIN"] + "/api/state")
                    self.assertEqual(err.exception.code, 401)
                    err.exception.close()
                    if attempt == 0:
                        # Use a file instead of Windows inherited anonymous
                        # pipes; assert the actual exclusive-authority error.
                        with tempfile.TemporaryFile() as output:
                            rival = subprocess.run(cmd, env=env, stdout=output,
                                stderr=subprocess.STDOUT, timeout=30)
                            output.seek(0)
                            diagnostic=output.read().decode("utf-8","replace")
                        self.assertNotEqual(rival.returncode, 0)
                        self.assertIn("Ya existe una autoridad de ejecución",diagnostic)
                finally:
                    proc.kill()
                    proc.wait(10)
            self.assertTrue(engine.state()["halted"])
            self.assertEqual(engine.orders(), [])
