"""Two explicit, read-only procedures from OpenClaw's installed runbooks."""
from contextlib import closing
from pathlib import Path
from threading import Thread
from uuid import uuid4
import json
import shutil
import sqlite3
import subprocess
import time

from backend.identity import Denied

ROLES = {"healthcheck": (27, 28, 35, 36, 37, 40), "diagnose-gateway": (13,)}
COMMANDS = {"healthcheck": ("security", "audit"), "diagnose-gateway": ("config", "validate")}
FILE = "openclaw-role-checks.sqlite3"
TABLE = """CREATE TABLE IF NOT EXISTS checks(
    id TEXT PRIMARY KEY,owner TEXT NOT NULL,role INTEGER NOT NULL,skill TEXT NOT NULL,
    agent TEXT NOT NULL,sha256 TEXT NOT NULL,started REAL NOT NULL,finished REAL,
    state TEXT NOT NULL,result TEXT)"""
INDEX = "CREATE INDEX IF NOT EXISTS owner_checks ON checks(owner,role,skill,started DESC)"


def _decode(row):
    if not row:
        return {"state": "never", "receipt": None}
    ident,role,name,agent,digest,started,finished,state,result = row
    return {"state": state, "receipt": {"id":ident, "role":role, "skill":name, "agent":agent,
            "procedure_sha256":digest, "started":started, "finished":finished,
            "native_command":"openclaw " + " ".join(COMMANDS[name]) + " --json",
            "result":json.loads(result) if result else None}}


def _last(db, owner, role, name):
    return db.execute("""SELECT id,role,skill,agent,sha256,started,finished,state,result
        FROM checks WHERE owner=? AND role=? AND skill=? ORDER BY started DESC LIMIT 1""",
        (owner,role,name)).fetchone()


def latest(directory, owner, role, name):
    path = Path(directory) / FILE
    if not path.is_file():
        return _decode(None)
    with closing(sqlite3.connect(path,timeout=2)) as db, db:
        # The process which launched this check may have been restarted.
        db.execute(TABLE)
        db.execute("UPDATE checks SET state='interrupted',finished=? WHERE state='running' AND started<?",
                   (time.time(),time.time()-300))
        return _decode(_last(db,owner,role,name))


def _invoke(name):
    cli = shutil.which("openclaw.cmd")
    if not cli:
        raise RuntimeError("OpenClaw ausente")
    res = subprocess.run([cli, *COMMANDS[name], "--json"], capture_output=True, encoding="utf-8",
                         errors="replace", timeout=240,
                         creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
    data = json.loads(res.stdout.lstrip("\ufeff \r\n\t"))
    if name == "healthcheck":
        summary = data["summary"]
        levels = ("critical","warn","info")
        if res.returncode or not all(type(summary.get(k)) is int and summary[k]>=0 for k in levels):
            raise ValueError("OpenClaw no devolvió el resumen de auditoría")
        return {"scope":"Auditoría local de OpenClaw", "counts":{k:summary[k] for k in levels}}
    if type(data.get("valid")) is not bool or (res.returncode and data["valid"]):
        raise ValueError("OpenClaw no devolvió la validación")
    return {"scope":"Validación del esquema de configuración de OpenClaw", "valid":data["valid"]}


def _run(path, ident, name):
    try:
        result = _invoke(name)
        state = "completed"
    except (OSError, RuntimeError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        result = {"error":type(exc).__name__}
        state = "failed"
    with closing(sqlite3.connect(path,timeout=3)) as db,db:
        db.execute("UPDATE checks SET state=?,finished=?,result=? WHERE id=? AND state='running'",
                   (state,time.time(),json.dumps(result,ensure_ascii=False),ident))


def start(directory, owner, role, name, agent, digest):
    path = Path(directory) / FILE
    now = time.time()
    ident = uuid4().hex
    with closing(sqlite3.connect(path,timeout=3)) as db,db:
        db.execute(TABLE)
        db.execute(INDEX)
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE checks SET state='interrupted',finished=? WHERE state='running' AND started<?",(now,now-300))
        last = _last(db,owner,role,name)
        if last and (last[7]=="running" or now-last[5]<120):
            return _decode(last)
        if db.execute("SELECT 1 FROM checks WHERE state='running'").fetchone():
            raise Denied(429,"Otra comprobación nativa de OpenClaw está en curso.")
        db.execute("INSERT INTO checks VALUES(?,?,?,?,?,?,?,NULL,'running',NULL)",
                   (ident,owner,role,name,agent,digest,now))
        row = _last(db,owner,role,name)
    Thread(target=_run,args=(path,ident,name),name="openclaw-native-check",daemon=True).start()
    return _decode(row)
