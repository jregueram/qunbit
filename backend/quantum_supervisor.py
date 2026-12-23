"""Restart only the observer owned by this API, never a live or unknown worker."""
from contextlib import closing
import logging
from pathlib import Path
import sqlite3
import threading
import time

from backend import quantum_observer
from engines.quantum.observer_health import atomic_json
from scripts.specialized_maintenance import specialized_operation

LOG = logging.getLogger(__name__)
JOURNALS = (
    ("qpu-expansion.sqlite3", "reservations", "remote_id"),
    ("qpu-market-pool/market.sqlite3", "jobs", "job_id"),
    ("qpu-multiproveedor/evidence.sqlite3", "work", "job_id"),
)
TERMINAL = frozenset(("completed", "failed", "closed", "late", "received", "refused", "invalid", "expired", "cancelled", "canceled"))
POLLABLE = frozenset(("pending", "submitted", "queued", "running"))


def reservations_safe(directory):
    """Fail closed on ambiguous remote submissions or unreadable known journals."""
    for name, table, remote in JOURNALS:
        path = (Path(directory) / name).resolve()
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                rows = db.execute(f"SELECT state, {remote} FROM {table}").fetchall()
            for state, remote_id in rows:
                if state in TERMINAL:
                    continue
                if state in POLLABLE and isinstance(remote_id, str) and remote_id.strip():
                    continue
                return False
        except (sqlite3.Error, OSError):
            return False
    return True


class Supervisor:
    def __init__(self, directory, child, *, starter=quantum_observer.start,
                 stopper=quantum_observer.stop, admission=specialized_operation,
                 check=reservations_safe, clock=time.monotonic):
        self.directory = Path(directory)
        self.child = child
        self.starter, self.stopper = starter, stopper
        self.admission, self.check, self.clock = admission, check, clock
        self.stop_event = threading.Event()
        self.delay = 15
        self.due = clock() + self.delay
        self.thread = None

    def report(self, state, exit_code=None):
        data = {"state": state, "at": time.time()}
        if isinstance(exit_code, int):
            data["exit_code"] = exit_code
        try:
            atomic_json(self.directory / "quantum-observer-supervisor.json", data)
        except OSError:
            LOG.warning("observer supervisor diagnostic unavailable")

    def step(self):
        if self.stop_event.is_set():
            return
        exit_code = self.child.poll() if self.child is not None else None
        if self.child is not None and exit_code is None:
            self.delay = 15
            self.due = self.clock() + self.delay
            return
        if self.clock() < self.due:
            return
        self.report("owned_worker_exited", exit_code)
        self.due = self.clock() + self.delay
        self.delay = min(300, self.delay * 2)
        try:
            with self.admission(self.directory / "maintenance-coordination", "qpu-observer-recovery") as gate:
                if not gate.acquired:
                    self.report("deferred_maintenance")
                    return
                if self.stop_event.is_set():
                    return
                if not self.check(self.directory):
                    self.report("deferred_unverified_reservations")
                    return
                # A child still alive is never restarted, even if its heartbeat is stale.
                if self.child is not None and self.child.poll() is None:
                    return
                self.child = self.starter(self.directory)
                self.report("spawned" if self.child is not None else "start_failed")
        except Exception as exc:
            # Do not log SDK messages, arguments or credentials.
            LOG.warning("observer supervisor recovery failed (%s)", type(exc).__name__)
            self.report("recovery_error")

    def run(self):
        try:
            while not self.stop_event.wait(5):
                self.step()
        finally:
            self.stopper(self.child)

    def launch(self):
        self.thread = threading.Thread(target=self.run, name="qpu-observer-supervisor", daemon=True)
        self.thread.start()
        return self

    def close(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=20)
            if self.thread.is_alive():
                LOG.warning("observer supervisor shutdown still pending")
        else:
            self.stopper(self.child)


def start(directory, authority=quantum_observer.AUTHORITY):
    if Path(directory).resolve() != Path(authority).resolve():
        return None
    # Keep the initial lifecycle owned by the API/publication path.
    child = quantum_observer.start(directory, authority)
    return Supervisor(directory, child).launch()


def stop(supervisor):
    if supervisor is not None:
        supervisor.close()
