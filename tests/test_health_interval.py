from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import TestCase, mock
from contextlib import closing, nullcontext
import sqlite3
import time
from scripts import health_interval as monitor


class HalfHourHealth(TestCase):
    def test_ledger_and_cooldown(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            file = directory / "paper_v2.sqlite3"
            with closing(sqlite3.connect(file)) as connection, connection:
                connection.executescript("""
                    CREATE TABLE cycles(id INTEGER, at REAL, equity INTEGER, duration_ms REAL);
                    CREATE TABLE portfolio(halted INTEGER);
                    CREATE TABLE fills(side TEXT);
                    CREATE TABLE market_fills(side TEXT);
                    INSERT INTO portfolio VALUES(1);
                    INSERT INTO fills VALUES('buy');
                    INSERT INTO market_fills VALUES('sell');""")
                connection.execute("INSERT INTO cycles VALUES(1, ?, 9000, 2)", (time.time(),))
            with (mock.patch.object(monitor, "DATA", directory), mock.patch.object(monitor, "config", return_value={}),
                  mock.patch.object(monitor, "qpu_health", return_value={"healthy": True}),
                  mock.patch.object(monitor, "specialized_operation", return_value=nullcontext(mock.Mock(acquired=True, operation_id="fixture"))),
                  mock.patch.object(monitor, "start_module") as start):
                first = monitor.sample({})
                self.assertEqual(first["ledger"]["equity_chf"], 90)
                self.assertEqual(first["ledger"]["executions"], {"buy":1,"sell":1})
                self.assertIn("pausa_activa", first["issues"])
                start.assert_called_once_with("backend.server", "--autonomous-paper")
                self.assertFalse(monitor.sample(first)["actions"])

    def test_healthy_service_and_mismatched_versions(self):
        local = dict(ai_engine_version="2026.12.6.12", release_version="2.0.0-beta.23", allocation_profile="autonomous_paper")
        remote = dict(ai_engine_version=local["ai_engine_version"], engine_connected=True)
        with (mock.patch.object(monitor, "ledger", return_value=dict(age_seconds=2,halted=False)),
              mock.patch.object(monitor, "qpu_health", return_value={"healthy": True}),
                  mock.patch.object(monitor, "specialized_operation", return_value=nullcontext(mock.Mock(acquired=True, operation_id="fixture"))),
                  mock.patch.object(monitor, "start_module") as start):
            for remote_version, issues in [(local["ai_engine_version"], []), ("old", ["versiones_sin_conciliar"])]:
                with mock.patch.object(monitor, "config", side_effect=[local, dict(remote, ai_engine_version=remote_version)]):
                    self.assertEqual(monitor.sample({})["issues"], issues)
            start.assert_not_called()
