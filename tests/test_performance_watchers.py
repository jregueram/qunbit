import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from backend.authority import exclusive
from market_replay.rank_forward import create
from scripts.performance_watchers import RANK, WATCHERS, active, rank_active, resume


class PerformanceWatchers(unittest.TestCase):
    def test_slow_interpreter_holds_startup_lock_until_it_is_ready_or_exits(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / "data/qunbit-v02"
            private = data / "morning-monitor"
            private.mkdir(parents=True)
            (data / "paper_v2.sqlite3").touch()
            with closing(sqlite3.connect(private / "observation.sqlite3")) as db:
                db.executescript("CREATE TABLE anchor(id); INSERT INTO anchor VALUES(1);")
            done = threading.Event()
            spec = (("test_watcher", *WATCHERS[0][1:]),)
            with (patch("scripts.performance_watchers.WATCHERS", spec),
                  patch("scripts.performance_watchers.STARTUP_WAIT_SECONDS", 0),
                  patch("scripts.performance_watchers.subprocess.Popen") as launch):
                proc = launch.return_value
                proc.wait.side_effect = lambda: done.wait(timeout=6)
                proc.poll.side_effect = lambda: 0 if done.is_set() else None
                try:
                    self.assertEqual(resume(root, sys.executable), {"test_watcher":"arrancando"})
                    self.assertEqual(resume(root, sys.executable), {"test_watcher":"otro arranque en curso"})
                    launch.assert_called_once()
                finally:
                    done.set()
                until = time.monotonic() + 4
                while True:
                    try:
                        with exclusive(private):
                            break
                    except RuntimeError:
                        if time.monotonic() >= until:
                            self.fail("El bloqueo de arranque sigue tomado después de finalizar el hijo")
                        time.sleep(.025)

    def test_completed_view_and_empty_or_absent_ranking_do_not_start(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / "data/qunbit-v02"
            private = data / "marcas-primeras-compras"
            private.mkdir(parents=True)
            (data / "paper_v2.sqlite3").touch()
            journal = root / "data/rank-forward.sqlite3"
            with closing(sqlite3.connect(private / "observacion.sqlite3")) as db:
                db.executescript("CREATE TABLE state(pending); CREATE VIEW pending_anchor AS SELECT 1 FROM state WHERE pending=1; INSERT INTO state VALUES(0);")
            with patch("scripts.performance_watchers.subprocess.Popen") as launch:
                self.assertEqual(resume(root, sys.executable), {})
                self.assertFalse(journal.exists())
                with closing(sqlite3.connect(journal)) as db:
                    create(db)
                self.assertEqual(resume(root, sys.executable), {})
                self.assertFalse(journal.with_name(journal.name + ".run").exists())
                launch.assert_not_called()
            # A legacy clean stop removed the PID and transient stop file.
            with closing(sqlite3.connect(journal)) as db, db:
                db.execute("INSERT INTO cohorts(slot,intent,plan,ranking) VALUES(1,1,'{}',x'00')")
            with patch("scripts.performance_watchers.subprocess.Popen") as launch:
                self.assertEqual(resume(root, sys.executable), {RANK: "requiere inicio explícito"})
                launch.assert_not_called()
            with closing(sqlite3.connect(journal)) as db, db:
                db.execute("DELETE FROM cohorts")
            with closing(sqlite3.connect(private / "observacion.sqlite3")) as db, db:
                db.execute("UPDATE state SET pending=1")
            with patch("scripts.performance_watchers.subprocess.Popen") as launch:
                launch.return_value.poll.return_value = launch.return_value.returncode = 0
                self.assertEqual(resume(root, sys.executable), {"market_replay.episode_bbo_forward": "finalizado"})
                self.assertEqual(launch.call_args.args[0],
                                 [sys.executable, "-m", "market_replay.episode_bbo_forward", "--watch", "--data", str(data)])
            with closing(sqlite3.connect(private / "observacion.sqlite3")) as db, db:
                db.execute("UPDATE state SET pending=0")
            with patch("scripts.performance_watchers.subprocess.Popen") as launch:
                self.assertEqual(resume(root, sys.executable), {})
                launch.assert_not_called()

    def test_existing_rank_lock_and_legacy_stop_do_not_restart(self):
        project = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / "data/qunbit-v02"
            data.mkdir(parents=True)
            (data / "paper_v2.sqlite3").touch()
            journal = root / "data/rank-forward.sqlite3"
            with closing(sqlite3.connect(journal)) as db:
                db.executescript("CREATE TABLE cohorts(slot INTEGER); INSERT INTO cohorts VALUES(1);")
            private = journal.with_name(journal.name + ".run")
            worker = root / "legacy.py"
            worker.write_text(
                "import os,sys,time\nfrom pathlib import Path\nfrom backend.authority import exclusive\n"
                "p=Path(sys.argv[1])\nwith exclusive(p):\n"
                "    (p/'pid').write_text(str(os.getpid()))\n"
                "    while not (p/'stop').exists(): time.sleep(.025)\n"
                "    (p/'stop').unlink(); (p/'pid').unlink()\n", encoding="utf-8")
            env = {**os.environ, "PYTHONPATH": str(project)}
            child = subprocess.Popen([sys.executable, str(worker), str(private)], cwd=root, env=env)
            try:
                deadline = time.monotonic() + 8
                while not (private / "pid").exists() and time.monotonic() < deadline:
                    time.sleep(.02)
                with patch("scripts.performance_watchers.subprocess.Popen") as launch:
                    self.assertTrue(rank_active(private))
                    self.assertEqual(resume(root, sys.executable), {RANK: "activo"})
                    launch.assert_not_called()
                subprocess.run([sys.executable, "-m", RANK, "--db", str(journal), "--stop"],
                               cwd=root, env=env, check=True, timeout=12)
                child.wait(timeout=8)
                self.assertFalse((private / "stop").exists())
                self.assertTrue((private / "paused").exists())
                with patch("scripts.performance_watchers.subprocess.Popen") as launch:
                    self.assertEqual(resume(root, sys.executable), {RANK: "detenido"})
                    launch.assert_not_called()
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=8)

    def test_concurrent_desktop_starts_recover_one_ranking_process(self):
        project = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / "data/qunbit-v02"
            data.mkdir(parents=True)
            (data / "paper_v2.sqlite3").touch()
            journal = root / "data/rank-forward.sqlite3"
            private = journal.with_name(journal.name + ".run")
            private.mkdir()
            # Explicitly activated empty journal, interrupted before its first market snapshot.
            with closing(sqlite3.connect(journal)) as db:
                create(db)
            (private / "enabled").touch()
            (private / "pid").write_text("9999999", encoding="ascii")
            children = []
            popen = subprocess.Popen
            def launch(*args, **kwargs):
                proc = popen(*args, **kwargs)
                children.append(proc)
                return proc
            try:
                with (patch.dict(os.environ, {"PYTHONPATH": str(project)}),
                      patch("scripts.performance_watchers.subprocess.Popen", side_effect=launch),
                      ThreadPoolExecutor(2) as pool):
                    states = list(pool.map(lambda _: resume(root, sys.executable)[RANK], range(2)))
                    self.assertEqual(len(children), 1)
                    self.assertIn("iniciado", states)
                    self.assertEqual(resume(root, sys.executable), {RANK: "activo"})
                    self.assertNotEqual((private / "pid").read_text(), "9999999")
                    with closing(sqlite3.connect(journal)) as db:
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM cohorts").fetchone()[0], 0)
            finally:
                if children:
                    (private / "stop").touch()
                for child in children:
                    child.wait(timeout=10)

    def test_explicit_rank_start_clears_pause_auto_resume_cannot_clear_it(self):
        project = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal = root / "test-rank.sqlite3"
            private = root / "test-rank.sqlite3.run"
            private.mkdir()
            with closing(sqlite3.connect(journal)) as db:
                create(db)
            (private / "enabled").touch()
            (private / "paused").touch()
            args = [sys.executable, "-B", "-m", RANK, "--db", str(journal), "--snapshot", str(root / "absent.gz")]
            env = {**os.environ, "PYTHONPATH": str(project)}
            subprocess.run([*args, "--resume-existing"], cwd=root, env=env, check=True, timeout=10)
            self.assertTrue((private / "paused").exists())
            self.assertFalse((private / "pid").exists())
            proc = subprocess.Popen(args, cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 8
                while not (private / "pid").exists() and time.monotonic() < deadline:
                    time.sleep(.025)
                self.assertTrue((private / "pid").exists())
                self.assertFalse((private / "paused").exists())
                self.assertTrue(rank_active(private))
                subprocess.run([*args, "--stop"], cwd=root, env=env, check=True, timeout=10)
                proc.wait(timeout=10)
                self.assertTrue((private / "paused").exists())
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

    def test_existing_cut_restarts_once_without_changing_samples(self):
        project = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / "data/qunbit-v02"
            private = data / "morning-monitor"
            self.assertEqual(resume(root, sys.executable), {})
            private.mkdir(parents=True)
            (data / "paper_v2.sqlite3").touch()
            self.assertEqual(resume(root, sys.executable), {})
            path = private / "observation.sqlite3"
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE anchor(id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO anchor VALUES(7)")
            db.commit()
            db.close()
            # A temporary process takes the same lock as the real watchers.
            # No real portfolio or market requests are involved.
            (root / "test_watcher.py").write_text(
                "import sys,time\nfrom pathlib import Path\nfrom scripts.performance_watchers import singleton\n"
                "d=Path(sys.argv[-1])/'morning-monitor'\n"
                "with singleton(d):\n"
                "    with (d/'starts').open('a') as f: f.write('1')\n"
                "    while not (d/'stop').exists(): time.sleep(.025)\n", encoding="utf-8")
            spec = (("test_watcher", *WATCHERS[0][1:]),)
            children = []
            popen = subprocess.Popen
            def launch(*args, **kwargs):
                child = popen(*args, **kwargs)
                children.append(child)
                return child
            def stop():
                (private / "stop").touch()
                deadline = time.monotonic() + 5
                while active(private) and time.monotonic() < deadline:
                    time.sleep(.04)
                for child in children:
                    child.wait(timeout=5)
            with (patch.dict(os.environ, {"PYTHONPATH": str(project)}),
                  patch("scripts.performance_watchers.WATCHERS", spec),
                  patch("scripts.performance_watchers.subprocess.Popen", side_effect=launch)):
                try:
                    self.assertEqual(resume(root, sys.executable), {"test_watcher": "iniciado"})
                    self.assertEqual(resume(root, sys.executable), {"test_watcher": "activo"})
                    stop()
                    (private / "stop").unlink()
                    self.assertEqual(resume(root, sys.executable), {"test_watcher": "iniciado"})
                    self.assertEqual((private / "starts").read_text(), "11")
                finally:
                    stop()
            db = sqlite3.connect(path)
            try:
                self.assertEqual(db.execute("SELECT id FROM anchor").fetchall(), [(7,)])
            finally:
                db.close()
