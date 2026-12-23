"""Serialize maintenance writers with an OS lock and a durable journal, independently of audit slots."""
from __future__ import annotations

from contextlib import closing, contextmanager, ExitStack
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import hmac
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import time
from uuid import uuid4

from backend.authority import exclusive
from scripts import maintenance_coordination as mc

_TICKET = "QUNBIT_OPERATION_TICKET"
_OPERATION = "QUNBIT_OPERATION_ID"
_PARENT = ContextVar("qunbit_specialized_operation", default=None)
_DELEGATIONS = """CREATE TABLE IF NOT EXISTS operation_delegations(
 operation_id TEXT PRIMARY KEY REFERENCES operations(id), digest TEXT NOT NULL,
 issuer_pid INTEGER NOT NULL, issuer_birth TEXT NOT NULL)"""


@dataclass(frozen=True)
class Gate:
    acquired: bool
    reason: str
    operation_id: str = ""
    _ticket: str = field(default="", repr=False)

    def child_env(self):
        env = detached_env()
        if self.acquired:
            env.update({_OPERATION: self.operation_id, _TICKET: self._ticket})
        return env


def detached_env():
    """A long-lived service must never retain a foreground writer's authority."""
    env = dict(os.environ)
    for key in ("QUNBIT_MAINT_TOKEN", _OPERATION, _TICKET):
        env.pop(key, None)
    return env


def _win_process_birth(pid):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel.OpenProcess
    open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_process.restype = wintypes.HANDLE
    times = kernel.GetProcessTimes
    times.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_uint64)] * 4
    times.restype = wintypes.BOOL
    wait = kernel.WaitForSingleObject
    wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    wait.restype = wintypes.DWORD
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL

    if not 0 < pid <= 0xffffffff:
        return ""
    handle = open_process(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        created, exited, kernel_time, user_time = (ctypes.c_uint64() for _ in range(4))
        ok = times(handle, *(ctypes.byref(t) for t in (created, exited, kernel_time, user_time)))
        if ok and created.value and wait(handle, 0) == 258:  # WAIT_TIMEOUT means still running
            return str(created.value)
        return ""
    finally:
        close(handle)


def process_birth(pid):
    """A recycled PID or abandoned foreground guard must never authorize a child."""
    if os.name == "nt":
        try:
            return _win_process_birth(int(pid))
        except (AttributeError, OSError, ValueError):
            return ""
    try:
        fields = Path(f"/proc/{int(pid)}/stat").read_text().rsplit(")", 1)[1].split()
        return fields[19] if fields[0] != "Z" else ""
    except (OSError, IndexError, ValueError):
        return ""


def issue(db, operation_id):
    birth = process_birth(os.getpid())
    if not birth:
        raise RuntimeError("operation_guard_process_unverified")
    db.execute(_DELEGATIONS)
    ticket = secrets.token_urlsafe(32)
    digest = hashlib.sha256(ticket.encode()).hexdigest()
    db.execute("INSERT INTO operation_delegations VALUES(?,?,?,?)",
               (operation_id, digest, os.getpid(), birth))
    return Gate(True, "acquired", operation_id, ticket)


def delegated(folder, operation, ticket):
    journal = folder / "journal.sqlite3"
    if not operation or not ticket or not journal.is_file():
        return False
    try:
        with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            row = db.execute("""SELECT d.digest,d.issuer_pid,d.issuer_birth FROM operation_delegations d
                JOIN operations o ON o.id=d.operation_id WHERE o.id=? AND o.state='running'""",
                (operation,)).fetchone()
    except sqlite3.Error:
        return False
    return bool(row and hmac.compare_digest(row[0], hashlib.sha256(ticket.encode()).hexdigest())
                and process_birth(row[1]) == row[2])


@contextmanager
def specialized_operation(directory, kind, *, owner_manual=False):
    """Hold the common fence for the whole foreground action; leave abrupt exits for reconciliation."""
    folder = Path(directory).resolve()
    note = mc.note_text(kind)
    existing = _PARENT.get()
    if existing is not None and existing[0] == folder and existing[2] == os.getpid():
        yield existing[1]
        return
    op, ticket = os.environ.get(_OPERATION), os.environ.get(_TICKET)
    if op or ticket:
        valid = delegated(folder, op, ticket)
        gate = Gate(True, "verified_parent", op, ticket) if valid else Gate(False, "invalid_parent_operation")
        yield gate
        return

    with ExitStack() as stack:
        try:
            stack.enter_context(exclusive(folder))
        except RuntimeError as exc:
            if not isinstance(exc.__cause__, OSError):
                raise
            yield Gate(False, "maintenance_lock_busy")
            return
        db = stack.enter_context(closing(sqlite3.connect(folder / "journal.sqlite3", timeout=3)))
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        db.executescript(mc.SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            state = mc.summary(db)
            active = state["active"]
            now = time.time()
            if state["operation"]:
                blocked = "unresolved_operation"
            elif active and not mc.audit_retired(db) and (now < active["heartbeat"] or (now < active["expires"] and not owner_manual)):
                blocked = "another_run_active"
            else:
                blocked = None
            if not blocked:
                if active and mc.audit_retired(db):
                    db.execute("UPDATE runs SET state='retired',heartbeat=?,expires=? WHERE state='active'",(now,now))
                    mc.event(db, active["id"], "retired_lease", "Obsolete audit lease; common lock is free")
                elif owner_manual and active:
                    db.execute("UPDATE runs SET state=? WHERE id=? AND state='active'",
                               ("interrupted" if now < active["expires"] else "expired", active["id"]))
                    mc.event(db, active["id"], "owner_handoff", "Owner manual maintenance; no open operation under common lock")
                ident = str(uuid4())
                op = str(uuid4())
                boot = mc.boot_id()
                # Negative IDs are unique historical operation slots, not scheduling windows.
                slot = min(-1, db.execute("SELECT coalesce(min(slot),0)-1 FROM runs").fetchone()[0])
                db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?)",
                           (ident, slot, "", "specialist", now, now, now))
                db.execute("INSERT INTO operations VALUES(?,?,?,'running',?,NULL,NULL)", (op, ident, boot, now))
                gate = issue(db, op)
                mc.event(db, ident, "owner_started" if owner_manual else "specialist_started", f"{op} {note}")
        if blocked:
            yield Gate(False, blocked)
            return
        reset = _PARENT.set((folder, gate, os.getpid()))
        error = True
        try:
            yield gate
            error = False
        finally:
            _PARENT.reset(reset)
            now = time.time()
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE operations SET state=?,ended=?,exit_code=? WHERE id=?",
                           ("needs_review" if error else "done", now, 1 if error else 0, op))
                db.execute("UPDATE runs SET state=?,heartbeat=?,expires=? WHERE id=?",
                           ("specialist_interrupted" if error else "specialist_finished", now, now, ident))
                db.execute("DELETE FROM operation_delegations WHERE operation_id=?", (op,))
                mc.event(db, ident, "operation_needs_review" if error else ("owner_finished" if owner_manual else "specialist_finished"), f"{op} {note}")
