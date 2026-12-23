"""Durable maintenance journal. Retired audit leases never govern owner or specialist work."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import time
from uuid import UUID, uuid4

from backend.authority import exclusive

ROOT = Path(__file__).resolve().parents[1]
DEFAULT = ROOT / "data/qunbit-v02/maintenance-coordination"
TTL = 12 * 60
PERIOD = 30 * 60
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
 id TEXT PRIMARY KEY,slot INTEGER NOT NULL UNIQUE,token_hash TEXT NOT NULL,
 state TEXT NOT NULL,started REAL NOT NULL,heartbeat REAL NOT NULL,expires REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_active ON runs(state) WHERE state='active';
CREATE TABLE IF NOT EXISTS operations(
 id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES runs(id),boot TEXT NOT NULL,
 state TEXT NOT NULL,started REAL NOT NULL,ended REAL,exit_code INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_operation ON operations((1))
 WHERE state IN ('running','needs_review');
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY,at REAL NOT NULL,
 run_id TEXT,kind TEXT NOT NULL,note TEXT NOT NULL);
"""


def refuse(reason, **fields):
    return {"ok": False, "acquired": False, "reason": reason, **fields}


def utc(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


def _win_kernel_boot_id():
    import ctypes

    # SystemTimeOfDayInformation starts with BootTime and CurrentTime in FILETIME ticks.
    info = (ctypes.c_int64 * 6)()
    size = ctypes.c_ulong()
    query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
    query.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]
    query.restype = ctypes.c_long
    status = query(3, ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(size))
    if status != 0 or size.value != ctypes.sizeof(info) or not 0 < info[0] <= info[1]:
        raise OSError("Windows boot time unavailable")
    return _win_boot_stamp(info[0])


def _win_boot_stamp(ticks):
    # WMI's CIM datetime has microsecond precision, even when .NET prints seven digits.
    utc_boot = datetime(1601, 1, 1) + timedelta(microseconds=ticks // 10)
    return utc_boot.isoformat(timespec="microseconds") + "0Z"


def _win_boot_id():
    try:
        return _win_kernel_boot_id()
    except (AttributeError, OSError, OverflowError):
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime().ToString('o')"],
            text=True, capture_output=True, check=True, timeout=12)
        stamp = result.stdout.strip()
        parsed = datetime.fromisoformat(stamp)
        if stamp != parsed.replace(tzinfo=None).isoformat(timespec="microseconds") + "0Z":
            raise ValueError("invalid Windows boot timestamp")
        return stamp


def boot_id():
    if os.name == "nt":
        return _win_boot_id()
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def _confirmed_prior_boot(recorded, current, started):
    if recorded == current:
        return False
    if os.name != "nt":
        return UUID(recorded) != UUID(current)
    # A clock correction can shift the boot timestamp during the same Windows session.
    # Require the verified new boot to postdate both the old boot and the operation.
    old, new = (datetime.fromisoformat(stamp) for stamp in (recorded, current))
    if not (old.utcoffset() == new.utcoffset() == timedelta(0)):
        raise ValueError("invalid Windows boot timestamp")
    return old + timedelta(seconds=5) < new and started < new.timestamp()

def slot_for(iso, now):
    if iso is None:
        return int(now // PERIOD) * PERIOD
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None or dt.second or dt.microsecond or int(dt.timestamp()) % PERIOD:
        raise ValueError("slot_requires_zoned_half_hour")
    slot = int(dt.timestamp())
    if slot > now + 300 or now >= slot + PERIOD:
        raise ValueError("slot_outside_execution_window")
    return slot


def note_text(s):
    if not s or not s.strip() or len(s) > 4000:
        raise ValueError("checkpoint_requires_1_to_4000_characters")
    return s.strip()


def event(db, run, kind, note):
    db.execute("INSERT INTO events(at,run_id,kind,note) VALUES(?,?,?,?)",
               (time.time(), run, kind, note))


def audit_retired(db):
    return bool(db.execute("SELECT 1 FROM events WHERE kind='audit_retired' LIMIT 1").fetchone())


def summary(db):
    active = db.execute("SELECT id,slot,state,heartbeat,expires FROM runs WHERE state='active'").fetchone()
    op = db.execute("SELECT id,run_id,state,started,ended,exit_code FROM operations WHERE state IN ('running','needs_review')").fetchone()
    last = db.execute("SELECT seq,at,run_id,kind,note FROM events WHERE kind IN ('initial','checkpoint','finished','reconciled') ORDER BY seq DESC LIMIT 1").fetchone()
    recent = db.execute("SELECT seq,at,run_id,kind,note FROM events ORDER BY seq DESC LIMIT 5").fetchall()
    return {"audits_retired": audit_retired(db), "active": dict(active) if active else None, "operation": dict(op) if op else None,
            "last_checkpoint": dict(last) if last else None, "latest_events": [dict(x) for x in recent]}


def valid(db, ident, token, now):
    row = db.execute("SELECT * FROM runs WHERE id=?", (ident,)).fetchone()
    if not token or not row or not hmac.compare_digest(row["token_hash"], hashlib.sha256(token.encode()).hexdigest()):
        return "invalid_credentials"
    if row["state"] != "active":
        return "closed_or_superseded"
    if now < row["heartbeat"] or now >= row["expires"]:
        return "lease_expired_or_clock_regressed"
    return None


def transact(db, args):
    now = time.time()
    cmd = args.command
    if cmd == "initialize":
        if db.execute("SELECT 1 FROM events LIMIT 1").fetchone():
            return {"ok": True, "initialized": False, **summary(db)}
        event(db, None, "initial", note_text(args.note))
        return {"ok": True, "initialized": True, **summary(db)}
    if cmd == "retire-audits":
        if db.execute("SELECT 1 FROM operations WHERE state IN ('running','needs_review')").fetchone():
            return refuse("unresolved_operation", **summary(db))
        if not audit_retired(db):
            db.execute("UPDATE runs SET state='retired',heartbeat=?,expires=? WHERE state='active'", (now, now))
            event(db, None, "audit_retired", note_text(args.note))
        return {"ok": True, **summary(db)}
    ident = str(UUID(args.run_id))
    unresolved = db.execute("SELECT * FROM operations WHERE state IN ('running','needs_review')").fetchone()
    if cmd == "reconcile":
        if not unresolved or unresolved["id"] != args.operation:
            return refuse("operation_not_current")
        if unresolved["state"] == "running" and not _confirmed_prior_boot(
                unresolved["boot"], boot_id(), unresolved["started"]):
            return refuse("owner_process_disappeared_same_boot_outcome_unknown",
                          operation=unresolved["id"])
        note = note_text(args.note)
        if not args.verified:
            return refuse("postcondition_must_be_verified")
        db.execute("UPDATE operations SET state='reconciled',ended=? WHERE id=?", (now, args.operation))
        db.execute("UPDATE runs SET state='interrupted' WHERE id=? AND state='active'",(unresolved["run_id"],))
        event(db, ident, "reconciled", f"{args.operation} {note}")
        return {"ok": True, **summary(db)}
    if unresolved:
        return refuse("unresolved_operation", **summary(db))
    if cmd == "claim":
        if audit_retired(db):
            return refuse("audit_retired", **summary(db))
        try:
            slot = slot_for(args.slot, now)
        except ValueError as exc:
            return refuse(str(exc))
        initial = summary(db)
        previous = initial["last_checkpoint"]
        if db.execute("SELECT 1 FROM runs WHERE id=?", (ident,)).fetchone():
            return refuse("run_id_already_used",previous=previous)
        high = db.execute("SELECT max(slot) FROM runs").fetchone()[0]
        if high is not None and slot <= high:
            return refuse("slot_already_claimed_or_stale",previous=previous)
        active = initial["active"]
        if active:
            if now < active["expires"] or now < active["heartbeat"]:
                return refuse("another_run_active",active=active,previous=previous)
            db.execute("UPDATE runs SET state='expired' WHERE id=?", (active["id"],))
            event(db, active["id"],"expired","Lease expired with no open operation")
        token = "q_" + secrets.token_urlsafe(32)
        db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?)", (ident,slot,
                   hashlib.sha256(token.encode()).hexdigest(),"active",now,now,now+TTL))
        event(db, ident,"claimed",utc(slot))
        return {"ok": True,"acquired": True,"run_id": ident,"token": token,"slot": utc(slot),
                "expires": utc(now+TTL),"previous":previous,"previous_events":initial["latest_events"]}
    problem = valid(db,ident,args.token or os.environ.get("QUNBIT_MAINT_TOKEN"),now)
    if problem:
        return refuse(problem)
    if cmd == "finish":
        note = note_text(args.note)
        db.execute("UPDATE runs SET state='finished',heartbeat=?,expires=? WHERE id=?",(now,now,ident))
        event(db,ident,"finished",note)
    elif cmd in ("heartbeat","checkpoint"):
        if cmd == "checkpoint":
            event(db,ident,"checkpoint",note_text(args.note))
        db.execute("UPDATE runs SET heartbeat=?,expires=? WHERE id=?",(now,now+TTL,ident))
    elif cmd == "guard":
        if not args.argv:
            return refuse("guard_requires_foreground_command")
        note = note_text(args.note or Path(args.argv[0]).name)
        op=str(uuid4())
        boot=boot_id()
        # Check again after measuring the boot identity, immediately before admitting work.
        now=time.time()
        problem=valid(db,ident,args.token or os.environ.get("QUNBIT_MAINT_TOKEN"),now)
        if problem:
            return refuse(problem)
        db.execute("INSERT INTO operations VALUES(?,?,?,'running',?,NULL,NULL)",(op,ident,boot,now))
        event(db,ident,"operation_started",f"{op} {note}")
        return {"ok":True,"operation_id":op}
    else:
        raise ValueError("unknown_command")
    return {"ok":True, **summary(db)}


def run(args):
    folder=Path(args.directory).resolve()
    journal=folder/"journal.sqlite3"
    if args.command=="status":
        if not journal.exists():
            return {"ok":True,"initialized":False,"active":None,"operation":None,"last_checkpoint":None}
        with closing(sqlite3.connect(journal.as_uri()+"?mode=ro",uri=True,timeout=3)) as db:
            db.row_factory=sqlite3.Row
            db.execute("BEGIN")
            return {"ok":True,"initialized":True,**summary(db)}
    try:
        with exclusive(folder):
            with closing(sqlite3.connect(journal,timeout=3)) as db:
                db.row_factory=sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA synchronous=FULL")
                db.executescript(SCHEMA)
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    result=transact(db,args)
                    if args.command=="guard" and result.get("operation_id"):
                        from scripts.specialized_maintenance import issue
                        delegation=issue(db,result["operation_id"])
                if args.command!="guard" or not result.get("operation_id"):
                    return result
                op=result["operation_id"]
                ident=str(UUID(args.run_id))
                try:
                    # Project commands must run in the foreground until their protected changes finish.
                    # A crash before recording their result leaves the operation visibly unresolved.
                    code=subprocess.run(args.argv,cwd=ROOT,check=False,env=delegation.child_env()).returncode
                except OSError as exc:
                    code=127
                    detail=type(exc).__name__
                else:
                    detail=f"exit={code}"
                now=time.time()
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("UPDATE operations SET state=?,ended=?,exit_code=? WHERE id=?",
                               ("done" if code==0 else "needs_review",now,code,op))
                    db.execute("UPDATE runs SET heartbeat=?,expires=? WHERE id=? AND state='active'",(now,now+TTL,ident))
                    db.execute("DELETE FROM operation_delegations WHERE operation_id=?", (op,))
                    event(db,ident,"operation_finished" if code==0 else "operation_needs_review",f"{op} {detail}")
                return {"ok":code==0,"operation_id":op,"exit_code":code,"needs_review":code!=0}
    except RuntimeError as exc:
        if isinstance(exc.__cause__,OSError):
            return refuse("maintenance_lock_busy")
        raise


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory",default=str(DEFAULT),help="Override only for isolated tests")
    subs=parser.add_subparsers(dest="command",required=True)
    subs.add_parser("status")
    init=subs.add_parser("initialize")
    init.add_argument("--note",required=True)
    retire=subs.add_parser("retire-audits")
    retire.add_argument("--note",required=True)
    for name in ("claim","heartbeat","checkpoint","guard","finish","reconcile"):
        sub=subs.add_parser(name)
        sub.add_argument("--run-id",required=True)
        if name=="claim":
            sub.add_argument("--slot")
        elif name=="reconcile":
            sub.add_argument("--operation",required=True)
            sub.add_argument("--verified",action="store_true")
            sub.add_argument("--note",required=True)
        else:
            sub.add_argument("--token")
            if name in ("checkpoint","finish","guard"):
                sub.add_argument("--note",required=name!="guard")
            if name=="guard":
                sub.add_argument("argv",nargs=argparse.REMAINDER)
    argv = sys.argv[1:]
    # Pre-prefix leases remain usable as separate --token arguments even when
    # the URL-safe random value begins with a dash that argparse treats as an option.
    if "--token" in argv:
        pos = argv.index("--token")
        if pos + 1 < len(argv):
            value = argv[pos + 1]
            if value.startswith("-") and len(value) == 43 and all(
                    c.isascii() and (c.isalnum() or c in "-_") for c in value):
                argv = argv[:pos] + ["--token=" + value] + argv[pos + 2:]
    args=parser.parse_args(argv)
    if args.command=="guard" and args.argv[:1]==["--"]:
        args.argv=args.argv[1:]
    try:
        outcome=run(args)
    except (ValueError,OSError,sqlite3.Error,subprocess.SubprocessError) as exc:
        outcome=refuse(str(exc) if isinstance(exc,ValueError) else type(exc).__name__)
    print(json.dumps(outcome,ensure_ascii=True),flush=True)
    return 0 if outcome.get("ok") else 3


if __name__=="__main__":
    sys.exit(main())
