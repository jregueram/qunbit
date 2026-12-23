import json
from pathlib import Path
from queue import Queue
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from backend import monitor
from paper_trading.v2_engine import Engine
from tests.test_v2_engine import Advisor, Frames


class LiveMonitor(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def test_guard_does_not_open_windows_outside_the_authority(self):
        with patch.object(monitor, "Monitor") as cls:
            self.assertIsNone(monitor.start_monitor(self.directory))
            with patch.object(monitor.sys, "platform", "linux"):
                self.assertIsNone(monitor.start_monitor(monitor.AUTHORITY))
            cls.assert_not_called()
        with (
            patch.object(monitor.sys, "platform", "win32"),
            patch.object(monitor, "AUTHORITY", self.directory),
            patch.object(monitor, "_owner", None),
            patch.object(monitor, "Monitor") as cls,
        ):
            instance = cls.return_value.start.return_value
            instance.stop.is_set.return_value = False
            self.assertIs(monitor.start_monitor(self.directory), instance)
            self.assertIs(monitor.start_monitor(self.directory), instance)
            cls.return_value.start.assert_called_once()

    def test_missing_data_stale_ledger_and_real_source_do_not_expose_secrets(self):
        empty = monitor.collect(self.directory)
        self.assertIn("sin datos", monitor.display_text(empty, time.time()))
        self.assertFalse((self.directory / "paper_v2.sqlite3").exists())
        feed = Frames()
        advisor = Advisor()
        engine = Engine(self.directory, advisor, feed=feed, clock=lambda: feed.now)
        for _ in range(2):
            feed.now += 1
            engine.step()
        prior = engine.orders()
        engine.universe = SimpleNamespace(
            rate=dict(
                ended_at=feed.now,
                observed_products=4288,
                compared_products=4150,
                noncomparable_products=138,
            )
        )
        engine.registry.physical = SimpleNamespace(
            health=dict(
                status="queued",
                active_job_id="test-job",
                backend="fixture-ibm",
                last_contact_at="2026-12-03T00:00:00Z",
                token="never-export-this",
                reason="sensitive raw error",
            )
        )
        with patch.object(monitor.time, "time", return_value=feed.now):
            snapshot = monitor.collect(self.directory, engine)
        view = monitor.display_text(snapshot, feed.now)
        for label in (
            "Ciclo 2",
            "Observados 4288",
            "Comparados 4150",
            "Sin comparación 138",
            "Trabajo en cola",
            "test-job",
            "CHF",
            "Compra",
            "Automática",
        ):
            self.assertIn(label, view)
        self.assertNotIn("sensitive raw error", json.dumps(snapshot))
        self.assertNotIn("never-export-this", json.dumps(snapshot))
        self.assertIn("desactualizado", monitor.display_text(snapshot, feed.now + 120))
        self.assertEqual(prior, engine.orders())

    def test_physical_receipt_is_historical_even_if_observer_is_ready(self):
        readings = dict(observed=100, providers=[dict(provider="IQM Resonance", ready=True,
                        job_id="finished", state="Esperando oportunidad compartida")],
                        receipts=[dict(provider="IQM Resonance", backend="garnet", job="finished",
                                       at=80, origin="prueba física")])
        record = {"provider_monitor": readings}
        current = monitor.display_text(record, 101)
        self.assertIn("DISPONIBLE SEGÚN OBSERVADOR", current)
        self.assertIn("HISTÓRICO · garnet", current)
        self.assertNotIn("· ACTIVO ·", current)
        self.assertNotIn("DISPONIBLE SEGÚN OBSERVADOR", monitor.display_text(record, 400))
        readings["providers"][0]["state"] = "En cola"
        self.assertIn("· ACTIVO ·", monitor.display_text(record, 102))

    def test_watchdog_reopens_only_after_previous_child_exits_and_closes_on_eof(self):
        spawned = Queue()

        def hidden(directory):
            proc = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            spawned.put(proc)
            return proc

        owner = monitor.Monitor(self.directory, None, spawn=hidden, interval=0.04)
        try:
            owner.start()
            one = spawned.get(timeout=4)
            owner.start()
            time.sleep(0.15)
            self.assertTrue(spawned.empty())
            self.assertIsNone(one.poll())
            one.terminate()
            one.wait(timeout=4)
            two = spawned.get(timeout=4)
            self.assertNotEqual(one.pid, two.pid)
        finally:
            owner.close()
        self.assertEqual(two.poll(), 0)  # Normal EOF from the owning process.
        self.assertFalse(owner.thread.is_alive())

    def test_watchdog_respects_clean_user_exit(self):
        spawned = Queue()
        def closing_console(directory):
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(.15)"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            spawned.put(proc)
            return proc
        owner = monitor.Monitor(self.directory, None, spawn=closing_console, interval=.04)
        try:
            owner.start()
            one = spawned.get(timeout=4)
            self.assertEqual(one.wait(timeout=4), 0)
            self.assertTrue(owner.stop.wait(4))
            self.assertTrue(spawned.empty())
        finally:
            owner.close()

    @unittest.skipUnless(
        sys.platform == "win32", "Sólo Windows ofrece el registro de ventanas."
    )
    def test_inherited_windows_event_excludes_second_authority_until_child_exits(self):
        real = subprocess.Popen

        def hidden(argv, **options):
            self.assertEqual(options["creationflags"], subprocess.CREATE_NEW_CONSOLE)
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
            return real(
                [argv[0], "-c", "import sys; sys.stdin.buffer.read()"], **options
            )

        with patch.object(monitor.subprocess, "Popen", side_effect=hidden):
            first = monitor.spawn_console(self.directory)
            self.assertIsNotNone(first)
            try:
                # The parent's event handle was already closed. Only the child
                # still owns it, including while a second authority is starting.
                self.assertIsNone(monitor.spawn_console(self.directory))
            finally:
                first.stdin.close()
                first.wait(timeout=4)
            second = monitor.spawn_console(self.directory)
            self.assertIsNotNone(second)
            second.stdin.close()
            self.assertEqual(second.wait(timeout=4), 0)
