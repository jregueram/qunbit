"""Real-process contention, durable fencing and interrupted maintenance."""
from contextlib import closing
from datetime import datetime, timezone
import concurrent.futures
import hashlib
import json
from pathlib import Path
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from uuid import uuid4

from scripts import maintenance_coordination as mc



def test_windows_boot_stamp_matches_cim_microseconds():
    epoch = datetime(1601, 1, 1, tzinfo=timezone.utc)
    instant = datetime(2026, 12, 6, 14, 29, 2, 491240, tzinfo=timezone.utc)
    span = instant - epoch
    ticks = ((span.days * 86400 + span.seconds) * 1000000 + span.microseconds) * 10
    for extra in range(10):
        assert mc._win_boot_stamp(ticks + extra) == "2026-12-06T14:29:02.4912400Z"


def test_windows_boot_id_falls_back_and_rejects_uncertain_identity(monkeypatch):
    def unavailable():
        raise OSError("native information unavailable")

    monkeypatch.setattr(mc, "_win_kernel_boot_id", unavailable)
    def cim(value):
        return subprocess.CompletedProcess([], 0, stdout=value)

    monkeypatch.setattr(mc.subprocess, "run", lambda *a, **k: cim("2026-12-06T14:29:02.4912400Z\n"))
    assert mc._win_boot_id() == "2026-12-06T14:29:02.4912400Z"
    monkeypatch.setattr(mc.subprocess, "run", lambda *a, **k: cim("2026-12-06"))
    with unittest.TestCase().assertRaises(ValueError):
        mc._win_boot_id()


def test_windows_reconciliation_requires_a_distinct_boot_after_operation(monkeypatch):
    monkeypatch.setattr(mc.os, "name", "nt")
    current = "2026-12-06T14:29:02.4912400Z"
    assert not mc._confirmed_prior_boot("2026-12-06T14:29:02.491240Z", current, 0)
    assert not mc._confirmed_prior_boot("2026-12-06T14:29:00.5000000Z", current, 0)
    prior = "2026-12-05T00:00:00.0000000Z"
    new = datetime.fromisoformat(current).timestamp()
    assert not mc._confirmed_prior_boot(prior, current, new + 900)
    assert mc._confirmed_prior_boot(prior, current, new - 900)


class Coordination(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.folder=self.root/"coordinator"
        self.db=self.folder/"journal.sqlite3"
        self.seed="Published fleet 73; pending checkpoint"
        self.cli("initialize","--note",self.seed)

    def command(self,*args):
        return [sys.executable,"-B","-m","scripts.maintenance_coordination",
                "--directory",str(self.folder),*map(str,args)]

    def cli(self,*args):
        return self.read(subprocess.run(self.command(*args),cwd=mc.ROOT,
                         capture_output=True,text=True,timeout=32))

    def read(self,p):
        self.assertIn(p.returncode,(0,3),str(p.stderr))
        return json.loads(p.stdout.strip().splitlines()[-1])

    def claim(self):
        return self.cli("claim","--run-id",str(uuid4()))

    def credentials(self,claim):
        return ["--run-id",claim["run_id"],"--token",claim["token"]]

    def next_slot_fixture(self):
        # Move the isolated journal forward relative to its previous slot, without waiting half an hour.
        with closing(sqlite3.connect(self.db)) as db,db:
            db.execute("UPDATE runs SET slot=slot-1800,heartbeat=heartbeat-1800,expires=expires-1800")

    def test_parallel_claims_one_winner_and_restart_handoff(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            results=list(pool.map(lambda _:self.claim(),range(5)))
        winners=[r for r in results if r.get("acquired")]
        self.assertEqual(len(winners),1)
        winner=winners[0]
        self.assertEqual(winner["previous"]["note"],self.seed)
        token=winner["token"]
        self.assertTrue(self.cli("checkpoint",*self.credentials(winner),"--note","last confirmed")["ok"])
        self.assertEqual(self.cli("status")["last_checkpoint"]["note"],"last confirmed")
        self.assertTrue(self.cli("finish",*self.credentials(winner),"--note","verified and done")["ok"])
        self.assertFalse(self.claim()["acquired"])
        self.assertFalse(self.cli("heartbeat",*self.credentials(winner))["ok"])
        self.next_slot_fixture()
        new=self.claim()
        self.assertEqual(new["previous"]["note"],"verified and done")
        self.assertNotEqual(new["token"],token)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT token_hash FROM runs WHERE id=?",(winner["run_id"],)).fetchone()[0],
                             hashlib.sha256(token.encode()).hexdigest())
        self.assertNotIn(token,self.db.read_bytes().decode("latin1"))

    def test_expired_and_invalid_claims_cannot_mutate(self):
        old=self.claim()
        self.assertFalse(self.cli("heartbeat","--run-id",old["run_id"],"--token","wrong")["ok"])
        self.next_slot_fixture()
        target=self.root/"never-created"
        stale=self.cli("guard",*self.credentials(old),"--",sys.executable,"-c",
                       "from pathlib import Path;Path(r'%s').touch()"%target)
        self.assertFalse(stale["ok"])
        self.assertFalse(target.exists())
        new=self.claim()
        self.assertTrue(new["acquired"])
        self.assertFalse(self.cli("finish",*self.credentials(old),"--note","stale")["ok"])
        self.assertFalse(self.cli("claim","--run-id",str(uuid4()),"--slot","2001-01-01T12:00:00+00:00")["ok"])

    def test_foreground_guard_outlives_lease_and_blocks_concurrent_mutation(self):
        winner=self.claim()
        ready=self.root/"ready"
        release=self.root/"release"
        code=("import pathlib,time; p=pathlib.Path(r'%s');p.touch();"
              "q=pathlib.Path(r'%s');end=time.monotonic()+15\n"
              "while not q.exists() and time.monotonic()<end: time.sleep(.05)"%(ready,release))
        proc=subprocess.Popen(self.command("guard",*self.credentials(winner),"--",sys.executable,"-c",code),
                              cwd=mc.ROOT,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            deadline=time.time()+23
            while time.time()<deadline and not ready.exists() and proc.poll() is None:
                time.sleep(.1)
            self.assertTrue(ready.exists())
            self.next_slot_fixture()
            self.assertEqual(self.claim()["reason"],"maintenance_lock_busy")
            second=self.cli("guard",*self.credentials(winner),"--",sys.executable,"-c","raise SystemExit(99)")
            self.assertEqual(second["reason"],"maintenance_lock_busy")
            self.assertEqual(self.cli("status")["operation"]["state"],"running")
        finally:
            release.touch()
            stdout,stderr=proc.communicate(timeout=20)
        self.assertEqual(proc.returncode,0,stderr)
        self.assertEqual(json.loads(stdout.splitlines()[-1])["exit_code"],0)
        self.assertIsNone(self.cli("status")["operation"])

    def test_incomplete_commands_require_a_durable_reconciliation(self):
        a=self.claim()
        result=self.cli("guard",*self.credentials(a),"--",sys.executable,"-c","raise SystemExit(8)")
        self.assertEqual(result["exit_code"],8)
        self.assertEqual(self.claim()["reason"],"unresolved_operation")
        op=result["operation_id"]
        rec=["reconcile","--run-id",str(uuid4()),"--operation",op,"--note","isolated result checked"]
        self.assertFalse(self.cli(*rec)["ok"])
        self.assertTrue(self.cli(*rec,"--verified")["ok"])
        self.assertFalse(self.cli("heartbeat",*self.credentials(a))["ok"])

    def test_abrupt_wrapper_death_cannot_be_released_by_date_or_same_boot(self):
        a=self.claim()
        ready=self.root/"ready"
        done=self.root/"done"
        payload=("import pathlib,time;pathlib.Path(r'%s').touch();time.sleep(4);pathlib.Path(r'%s').touch()"%(ready,done))
        # Use the base interpreter so the PID is the actual guard on Windows.
        command=self.command("guard",*self.credentials(a),"--",sys.executable,"-c",payload)
        command[0]=getattr(sys,"_base_executable",sys.executable)
        env=dict(os.environ,PYTHONPATH=os.pathsep.join(sys.path))
        proc=subprocess.Popen(command,cwd=mc.ROOT,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            deadline=time.time()+22
            while time.time()<deadline and not ready.exists() and proc.poll() is None:
                time.sleep(.1)
            self.assertTrue(ready.exists())
        finally:
            proc.kill()
            proc.wait(timeout=6)
        self.next_slot_fixture()
        self.assertEqual(self.claim()["reason"],"unresolved_operation")
        op=self.cli("status")["operation"]["id"]
        args=["reconcile","--run-id",str(uuid4()),"--operation",op,"--verified","--note","verified durable outcome"]
        self.assertEqual(self.cli(*args)["reason"],"owner_process_disappeared_same_boot_outcome_unknown")
        deadline=time.time()+10
        while not done.exists() and time.time()<deadline:
            time.sleep(.1)
        self.assertTrue(done.exists())
        with closing(sqlite3.connect(self.db)) as db,db:
            prior_boot = "2001-01-01T00:00:00.0000000Z" if os.name == "nt" else str(uuid4())
            prior_start = datetime(2001, 1, 2, tzinfo=timezone.utc).timestamp()
            db.execute("UPDATE operations SET boot=?,started=? WHERE id=?", (prior_boot, prior_start, op))
        self.assertTrue(self.cli(*args)["ok"])
        self.assertTrue(self.claim()["acquired"])
