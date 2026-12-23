from pathlib import Path
import json
import os
import hashlib
import sqlite3
from contextlib import closing
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from uuid import uuid4

from scripts import health_interval as health
from scripts import maintenance_coordination as coordination
from scripts.specialized_maintenance import specialized_operation


class SpecialistFence(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows process identity")
    def test_native_handle_uses_creation_filetime_and_rejects_dead_guard(self):
        from scripts.specialized_maintenance import process_birth
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                              stdin=subprocess.PIPE) as guard:
            birth = process_birth(guard.pid)
            self.assertTrue(birth.isdecimal())
            self.assertEqual(process_birth(guard.pid), birth)
            guard.communicate(input=b"", timeout=10)
            self.assertEqual(process_birth(guard.pid), "")
        self.assertEqual(process_birth(-1), "")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # Independent synthetic journal must not inherit the live publisher delegation.
        from scripts.specialized_maintenance import detached_env
        self.enterContext(mock.patch.dict(os.environ, detached_env(), clear=True))
        self.base = Path(temp.name)
        self.folder = self.base / "maintenance-coordination"

    def cli(self, *args):
        proc = subprocess.run([sys.executable, "-B", "-m", "scripts.maintenance_coordination",
                               "--directory", str(self.folder), *args], cwd=coordination.ROOT,
                              text=True, capture_output=True, timeout=35)
        self.assertIn(proc.returncode, (0, 3), proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def child(self, env):
        source = ("import sys; from scripts.specialized_maintenance import specialized_operation as gate\n"
                  "with gate(sys.argv[1], 'despliegue-hijo') as g: print(g.acquired, g.reason, g.operation_id)")
        return subprocess.check_output([sys.executable, "-B", "-c", source, str(self.folder)],
                                       env=env, cwd=coordination.ROOT, text=True, timeout=20).strip()

    def test_standalone_fences_ab_and_authenticates_only_its_own_child(self):
        with specialized_operation(self.folder, "publicador") as g:
            self.assertTrue(g.acquired)
            self.assertEqual(self.cli("claim", "--run-id", str(uuid4()))["reason"], "maintenance_lock_busy")
            self.assertIn("maintenance_lock_busy", self.child(dict(os.environ)))
            env = g.child_env()
            self.assertIn("verified_parent " + g.operation_id, self.child(env))
            with specialized_operation(self.folder, "adb-delegado") as nested:
                self.assertEqual(nested.operation_id, g.operation_id)
            invalid = dict(env, QUNBIT_OPERATION_TICKET="invalid")
            self.assertIn("False invalid_parent_operation", self.child(invalid))
        self.assertIn("False invalid_parent_operation", self.child(env))
        self.assertTrue(self.cli("claim", "--run-id", str(uuid4()))["acquired"])

    def test_guarded_official_child_works_without_passing_a_lease_token(self):
        claim = self.cli("claim", "--run-id", str(uuid4()))
        expected = self.base / "ran"
        source = ("import os,sys; from pathlib import Path; from scripts.specialized_maintenance import specialized_operation as gate\n"
                  "with gate(sys.argv[1],'publicador') as g:\n"
                  " assert g.acquired and g.reason=='verified_parent' and 'QUNBIT_MAINT_TOKEN' not in os.environ\n"
                  " Path(sys.argv[2]).write_text(g.operation_id)")
        result = self.cli("guard", "--run-id", claim["run_id"], "--token", claim["token"], "--",
                          sys.executable, "-B", "-c", source, str(self.folder), str(expected))
        self.assertTrue(result["ok"], result)
        self.assertEqual(expected.read_text(), result["operation_id"])

    def test_ab_lease_blocks_supervisor_repair_and_its_measurement_stays_available(self):
        claim = self.cli("claim", "--run-id", str(uuid4()))
        self.assertTrue(claim["acquired"])
        (self.base / "paper_v2.sqlite3").touch()
        with (mock.patch.object(health, "DATA", self.base), mock.patch.object(health, "config", return_value={}),
              mock.patch.object(health, "ledger", return_value={"age_seconds": 2, "halted": False}),
              mock.patch.object(health, "start_module") as start):
            sample = health.sample({})
            self.assertEqual(sample["repair_deferred"], "another_run_active")
            self.assertEqual(sample["ledger"]["age_seconds"], 2)
            self.assertEqual(sample["actions"], [])
            start.assert_not_called()
        with specialized_operation(self.folder, "actualizador") as gate:
            self.assertFalse(gate.acquired)
            self.assertEqual(gate.reason, "another_run_active")

    def test_monitor_resumes_only_pending_and_requires_health_receipt_before_closure(self):
        from scripts import tablet_delivery
        installed = {"tablet": {"state": "installed", "versionCode": 77}}
        with (mock.patch.object(tablet_delivery, "pending", create=True, return_value=False),
              mock.patch.object(tablet_delivery, "resume", create=True) as resume):
            self.assertIsNone(health.delivery_followup(self.base))
            resume.assert_not_called()
        with (mock.patch.object(tablet_delivery, "pending", create=True, side_effect=[True, True]),
              mock.patch.object(tablet_delivery, "resume", create=True, return_value=installed)):
            result = health.delivery_followup(self.base)
            self.assertEqual(result, {"state": "pendiente", "devices": {"tablet": "installed"}})
        with (mock.patch.object(tablet_delivery, "pending", create=True, side_effect=[True, False]),
              mock.patch.object(tablet_delivery, "resume", create=True, return_value=installed)):
            self.assertEqual(health.delivery_followup(self.base)["state"], "comprobado")
        with (mock.patch.object(tablet_delivery, "pending", create=True, return_value=True),
              mock.patch.object(tablet_delivery, "resume", create=True, return_value={"deferred": "maintenance_lock_busy"})):
            self.assertEqual(health.delivery_followup(self.base)["deferred"], "maintenance_lock_busy")
        with (mock.patch.object(tablet_delivery, "pending", create=True, return_value=True),
              mock.patch.object(tablet_delivery, "resume", create=True, side_effect=ValueError("invalid manifest"))):
            self.assertEqual(health.delivery_followup(self.base)["state"], "incidencia")

    def test_orphan_cannot_reuse_ticket_after_specialist_guard_disappears(self):
        path = self.base / "fixture.json"
        code = ("import json, sys, time; from pathlib import Path; "
                "from scripts.specialized_maintenance import specialized_operation as gate\n"
                "with gate(sys.argv[1], 'fixture') as g:\n"
                " assert g.acquired\n"
                " env = g.child_env()\n"
                " Path(sys.argv[2]).write_text(json.dumps({k:v for k,v in env.items() "
                "if k.startswith('QUNBIT_OPERATION_')}))\n"
                " time.sleep(30)")
        executable = getattr(sys, "_base_executable", sys.executable)
        proc = subprocess.Popen([executable, "-B", "-c", code, str(self.folder), str(path)],
                                cwd=coordination.ROOT, env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 20
            while not path.is_file() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertTrue(path.is_file())
        finally:
            proc.kill()
            proc.wait(timeout=8)
        env = dict(os.environ, **json.loads(path.read_text()))
        self.assertIn("invalid_parent_operation", self.child(env))
        self.assertEqual(self.cli("claim", "--run-id", str(uuid4()))["reason"], "unresolved_operation")
        self.assertEqual(self.cli("status")["operation"]["state"], "running")

    def test_old_dash_prefixed_lease_can_finish_and_new_tokens_are_option_safe(self):
        claim = self.cli("claim", "--run-id", str(uuid4()))
        self.assertTrue(claim["token"].startswith("q_"))
        old_token = "-" + "a" * 42
        with closing(sqlite3.connect(self.folder / "journal.sqlite3")) as db, db:
            db.execute("UPDATE runs SET token_hash=? WHERE id=?",
                       (hashlib.sha256(old_token.encode()).hexdigest(), claim["run_id"]))
        result = self.cli("finish", "--run-id", claim["run_id"], "--token", old_token,
                          "--note", "legacy credential consumed")
        self.assertTrue(result["ok"])

    def test_partial_specialist_failure_requires_review_before_any_writer(self):
        with self.assertRaisesRegex(ValueError, "partial"):
            with specialized_operation(self.folder, "publicador") as gate:
                self.assertTrue(gate.acquired)
                raise ValueError("partial")
        self.assertEqual(self.cli("claim", "--run-id", str(uuid4()))["reason"], "unresolved_operation")
        with specialized_operation(self.folder, "supervisor") as gate:
            self.assertFalse(gate.acquired)
            self.assertEqual(gate.reason, "unresolved_operation")
        state = self.cli("status")
        self.assertEqual(state["operation"]["state"], "needs_review")
        self.assertTrue(self.cli("reconcile", "--run-id", str(uuid4()), "--operation",
                                 state["operation"]["id"], "--verified", "--note", "verificacion aislada")["ok"])
        with specialized_operation(self.folder, "siguiente") as gate:
            self.assertTrue(gate.acquired)
