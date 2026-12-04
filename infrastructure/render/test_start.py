"""Comprobaciones del Web Service con disco y del modo de importación."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from werkzeug.test import Client
from werkzeug.wrappers import Response
from infrastructure.render import start


ORIGIN = "https://qunbit-service.onrender.com"


class RenderStartup(unittest.TestCase):
    def test_platform_origin_and_port(self):
        self.assertEqual(
            start.address({"RENDER_EXTERNAL_URL": ORIGIN, "PORT": "10005"}),
            (ORIGIN, 10005),
        )
        for value in (
            "",
            "http://localhost",
            "https://keys@qunbit.onrender.com",
            ORIGIN + "/subdir",
            ORIGIN + ".test",
            ORIGIN + ":443",
            ORIGIN + "?x=1",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                start.address({"RENDER_EXTERNAL_URL": value})
        with self.assertRaises(ValueError):
            start.address(
                {
                    "RENDER_EXTERNAL_URL": ORIGIN,
                    "QUNBIT_PUBLIC_ORIGIN": "http://127.0.0.1",
                }
            )
        with self.assertRaises(ValueError):
            start.address({"RENDER_EXTERNAL_URL": ORIGIN, "PORT": "0"})

    def test_existing_directory_is_insufficient_without_writable_mount(self):
        disk = Path("/var/data/qunbit")
        for path, mode, kind in (
            ("/", "rw", "ext4"),
            ("/var/data", "rw", "ext4"),
            (disk.as_posix(), "ro", "ext4"),
            (disk.as_posix(), "rw", "tmpfs"),
            (disk.as_posix(), "rw", "overlay"),
        ):
            with (
                self.subTest(path=path, mode=mode, kind=kind),
                self.assertRaises(RuntimeError),
            ):
                start.require_disk(
                    disk, f"34 28 8:16 / {path} {mode},relatime - {kind} /dev/disk rw"
                )
        start.require_disk(
            disk,
            "34 28 8:16 /bound/directory /var/data/qunbit rw,relatime - ext4 /dev/disk rw",
        )

    def test_maintenance_has_health_and_never_opens_portfolio(self):
        client = Client(start.importing, Response)
        self.assertEqual(client.get("/healthz").json, {"status": "awaiting_import"})
        for method, path in (
            ("GET", "/"),
            ("GET", "/api/config"),
            ("POST", "/api/login"),
        ):
            self.assertEqual(client.open(path, method=method).status_code, 503)
        with (
            TemporaryDirectory() as tmp,
            patch.object(start, "serve") as serve,
            patch.object(start, "runtime") as runtime,
        ):
            start.run(Path(tmp), 0)
            serve.assert_called_once()
            runtime.assert_not_called()
            self.assertFalse(any(Path(tmp).iterdir()))

    def test_restored_application_keeps_host_and_session_checks(self):
        from agents.registry import Registry
        from backend.identity import Accounts, Settings
        from paper_trading.v2_engine import Engine
        from threading import Thread

        with (
            TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"QUNBIT_PUBLIC_ORIGIN": ORIGIN}),
        ):
            data = Path(tmp) / "portfolio"
            data.mkdir()
            Accounts(data / "identity.sqlite3", Settings(ORIGIN))
            roles = Registry(data / "agents.sqlite3")
            Engine(data, roles)
            roles.close()

            def observe(server):
                worker = Thread(target=server.run)
                worker.start()
                try:
                    local = f"http://127.0.0.1:{server.effective_port}"
                    with urlopen(local + "/healthz", timeout=3) as reply:
                        self.assertEqual(json.load(reply), {"status": "ok"})
                    req = Request(
                        local + "/api/config",
                        headers={"Host": "qunbit-service.onrender.com"},
                    )
                    with urlopen(req, timeout=3) as reply:
                        self.assertEqual(json.load(reply)["origin"], ORIGIN)
                    for target, status in (
                        (Request(local + "/api/config"), 403),
                        (
                            Request(
                                local + "/api/state",
                                headers={"Host": "qunbit-service.onrender.com"},
                            ),
                            401,
                        ),
                    ):
                        with self.assertRaises(HTTPError) as err:
                            urlopen(target, timeout=3)
                        self.assertEqual(err.exception.code, status)
                        err.exception.close()
                finally:
                    server.close()
                    worker.join(timeout=5)
                self.assertFalse(worker.is_alive())

            with (
                patch.object(start, "serve", side_effect=observe) as serve,
                patch.object(Engine, "start"),
                patch.object(Registry, "enable_public_sources"),
            ):
                start.run(Path(tmp), 0)
                serve.assert_called_once()


if __name__ == "__main__":
    unittest.main()
