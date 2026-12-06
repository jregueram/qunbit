"""Owner-scoped Android package observations from signed-in application sessions."""
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from backend.identity import Denied


def receive(directory, owner, body, now):
    fields = {"action", "device_id", "device_name", "package", "versionCode", "versionName"}
    device, name = body.get("device_id"), body.get("device_name")
    code, version = body.get("versionCode"), body.get("versionName")
    if (set(body) != fields or body.get("package") != "ch.investai.terminal"
            or not isinstance(device, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", device)
            or not isinstance(name, str) or not 1 <= len(name) <= 100 or not name.isprintable()
            or type(code) is not int or not 1 <= code <= 2147483647
            or not isinstance(version, str) or not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}", version)):
        raise Denied(400, "Recibo de versión Android incorrecto.")
    path = Path(directory) / "qwen-devices.sqlite3"
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS android_versions(
            owner TEXT NOT NULL, device TEXT NOT NULL, name TEXT NOT NULL,
            code INTEGER NOT NULL, version TEXT NOT NULL, reported REAL NOT NULL,
            PRIMARY KEY(owner,device))""")
        db.execute("""INSERT INTO android_versions VALUES(?,?,?,?,?,?)
            ON CONFLICT(owner,device) DO UPDATE SET name=excluded.name,code=excluded.code,
            version=excluded.version,reported=excluded.reported
            WHERE excluded.reported>=android_versions.reported AND
            (excluded.code!=android_versions.code OR excluded.version!=android_versions.version OR
             excluded.name!=android_versions.name OR excluded.reported>=android_versions.reported+60)""",
            (owner,device,name,code,version,now))
    return {"accepted": True}


def reports(directory, owner):
    path = Path(directory) / "qwen-devices.sqlite3"
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='android_versions'").fetchone():
            return []
        rows = db.execute("""SELECT device,name,code,version,reported FROM android_versions
            WHERE owner=? ORDER BY reported DESC,device LIMIT 100""", (owner,))
        return [dict(device=d, name=n, versionCode=c, versionName=v, reportedAt=t) for d,n,c,v,t in rows]
