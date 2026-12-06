"""Reanuda únicamente los diarios prospectivos ya activados en el HP."""

from contextlib import closing, contextmanager, ExitStack
import errno
import os
from pathlib import Path
import sqlite3
import subprocess
from backend.process_lifecycle import spawn, shutdown
import threading
import time

from backend.authority import exclusive

WATCHERS = (
    ("scripts.morning_paper", "morning-monitor", "observation.sqlite3", "anchor"),
    ("scripts.frozen_portfolio", "comparacion-inventario", "observacion.sqlite3", "baseline"),
    ("market_replay.episode_bbo_forward", "marcas-primeras-compras", "observacion.sqlite3", "pending_anchor"),
)
RANK = "market_replay.rank_forward"
STARTUP_WAIT_SECONDS = 4


@contextmanager
def singleton(directory, *, probe=False):
    with (directory / "observador.lock").open("a+b") as handle:
        handle.seek(0, 2)
        if not handle.tell():
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        marker = directory / "observador.pid"
        if probe:
            marker.unlink(missing_ok=True)
            yield
        else:
            marker.write_text(str(os.getpid()), encoding="ascii")
            try:
                yield
            finally:
                marker.unlink(missing_ok=True)


def active(directory):
    try:
        with singleton(directory, probe=True):
            return False
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EAGAIN):
            raise
        return True


def rank_active(directory):
    """The original ranking worker holds executor.lock for its entire life."""
    try:
        with exclusive(directory):
            (directory / "pid").unlink(missing_ok=True)
            return False
    except RuntimeError as exc:
        if getattr(exc.__cause__, "errno", None) not in (errno.EACCES, errno.EAGAIN):
            raise
        return True


def has_cut(path, table, *, allow_empty=False):
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?", (table,)).fetchone()
        return bool(exists) and (allow_empty or db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None)


def existing_legacy_watch(python):
    """The first Windows morning watcher predates its lock. Let it finish normally."""
    if os.name != "nt":
        return False
    query = (
        "$p=Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
        "Where-Object { $_.ExecutablePath -eq $env:QUNBIT_WATCH_INTERPRETER -and "
        "$_.CommandLine -match '\\s-m\\s+scripts\\.morning_paper\\s+--watch\\s*$' }; "
        "if ($p) { exit 0 }; exit 1"
    )
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", query],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env={**os.environ, "QUNBIT_WATCH_INTERPRETER": str(python)},
                            timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
    return result.returncode == 0


def release_after_start(lock, child, marker):
    # Keep competing desktop launches out even when Python takes longer than
    # the interactive startup wait. The worker takes its own lifetime lock.
    with lock:
        while child.poll() is None and not marker.exists():
            time.sleep(.2)


def resume(root, python):
    data = root / "data/qunbit-v02"
    if not (data / "paper_v2.sqlite3").is_file():
        return {}
    outcomes = {}
    studies = [(module, data / folder, data / folder / database, table, ["--watch", "--data", str(data)])
               for module, folder, database, table in WATCHERS]
    journal = root / "data/rank-forward.sqlite3"
    studies.append((RANK, journal.with_name(journal.name + ".run"), journal, "cohorts",
                    ["--resume-existing", "--db", str(journal), "--snapshot", str(data / "market-universe.json.gz")]))
    for module, private, database, table, arguments in studies:
        ranking = module == RANK
        running = rank_active if ranking else active
        guard = private / "arranque" if ranking else private
        try:
            if module == "scripts.morning_paper" and (private / "cohorts").is_dir():
                from scripts.morning_paper import observation_directory
                database = observation_directory(data) / database.name
            if not has_cut(database, table, allow_empty=ranking and (private / "enabled").is_file()):
                continue
            with ExitStack() as locks:
                locks.enter_context(exclusive(guard))
                if ranking:
                    if (private / "stop").exists():
                        (private / "paused").touch()
                    if (private / "paused").exists():
                        outcomes[module] = "detenido"
                        continue
                    if not (private / "enabled").exists():
                        # The old worker removed its PID on an intentional exit.
                        # A stopped legacy journal alone cannot authorize a restart.
                        if not ((private / "pid").exists() or
                                ((private / "executor.lock").exists() and rank_active(private))):
                            outcomes[module] = "requiere inicio explícito"
                            continue
                        (private / "enabled").touch()
                # The last pair may have arrived between the eligibility check and the lock.
                if not has_cut(database, table, allow_empty=ranking and (private / "enabled").is_file()):
                    continue
                if (module == "scripts.morning_paper" and not (private / "observador.lock").exists()
                        and existing_legacy_watch(python)) or running(private):
                    outcomes[module] = "activo"
                    continue
                with (private / "arranque-observador.log").open("a", encoding="utf-8") as log:
                    child = spawn([str(python), "-m", module, *arguments],
                                             cwd=root, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                             creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
                threading.Thread(target=child.wait, daemon=True).start()
                # The child creates this marker after acquiring its lifetime lock.
                # Probing the lock during interpreter startup could defeat its acquisition.
                marker = private / ("pid" if ranking else "observador.pid")
                until = time.monotonic() + STARTUP_WAIT_SECONDS
                while time.monotonic() < until and child.poll() is None and not marker.exists():
                    time.sleep(.1)
                if child.poll() is not None:
                    outcomes[module] = "finalizado" if child.returncode == 0 else "falló el inicio"
                elif marker.exists():
                    outcomes[module] = "iniciado"
                else:
                    threading.Thread(target=release_after_start, args=(locks.pop_all(), child, marker),
                                     daemon=True).start()
                    outcomes[module] = "arrancando"
        except RuntimeError:
            outcomes[module] = "otro arranque en curso"
        except (OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
            outcomes[module] = type(exc).__name__
            if private.is_dir():
                try:
                    with (private / "arranque-observador.log").open("a", encoding="utf-8") as log:
                        print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), type(exc).__name__, file=log)
                except OSError:
                    pass
    return outcomes
