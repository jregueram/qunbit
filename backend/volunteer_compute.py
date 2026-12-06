"""Public-candle work from consenting installations. No account key in the registry."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time

from backend import cooperative_compute as candles
from backend.identity import Denied

FAMILIES = {"iphone", "ipad", "xiaomi-pad", "redmi", "android", "web"}
CORES = {"1-2", "3-4", "5-8", "9+", "unknown"}
DATABASE = "volunteer-installations.sqlite3"
PREFIX = "volunteer-"


def digest(raw):
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9a-f]{64}", raw):
        raise Denied(401, "Credencial de instalación inválida")
    return sha256(bytes.fromhex(raw)).hexdigest()


@contextmanager
def registry(directory):
    with closing(sqlite3.connect(Path(directory) / DATABASE, timeout=3)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS devices (
            credential TEXT PRIMARY KEY, device TEXT UNIQUE NOT NULL,
            family TEXT NOT NULL, cores TEXT NOT NULL)""")
        # Serialize a claim/receipt with revocation. The work queue is a separate database.
        db.execute("BEGIN IMMEDIATE")
        yield db


def enroll(directory, body):
    if set(body) != {"credential", "family", "cores", "consent"} or body["consent"] is not True:
        raise Denied(400, "Confirma la aportación voluntaria en este dispositivo")
    key = digest(body["credential"])
    family, cores = body["family"], body["cores"]
    if not isinstance(family, str) or family not in FAMILIES or not isinstance(cores, str) or cores not in CORES:
        raise Denied(400, "Familia o capacidad de dispositivo inválida")
    with registry(directory) as db:
        row = db.execute("SELECT device FROM devices WHERE credential=?", (key,)).fetchone()
        if row is None:
            device = secrets.token_hex(12)
            db.execute("INSERT INTO devices VALUES (?,?,?,?)", (key, device, family, cores))
        else:
            device = row[0]
    return {"enrolled": True, "device": device}


def perform(directory, action, body):
    fields = {"credential", "id", "token", "result"} if action == "complete" else {"credential"}
    if set(body) != fields:
        raise Denied(400, "Campos de trabajo inválidos")
    key = digest(body["credential"])
    with registry(directory) as db:
        row = db.execute("SELECT device FROM devices WHERE credential=?", (key,)).fetchone()
        if row is None:
            if action == "revoke":
                return {"revoked": True}
            raise Denied(401, "Instalación sin autorización")
        worker = PREFIX + row[0]
        if action == "revoke":
            with closing(candles.queue.connect(directory)) as jobs, jobs:
                jobs.execute("BEGIN IMMEDIATE")
                jobs.execute("""UPDATE jobs SET state='queued',worker=NULL,token=NULL,lease_until=NULL
                    WHERE owner=? AND kind=? AND worker=? AND state='running'""", (candles.POOL, candles.KIND, worker))
                jobs.execute("UPDATE jobs SET worker='retired-volunteer',token=NULL WHERE owner=? AND kind=? AND worker=?",
                             (candles.POOL, candles.KIND, worker))
            db.execute("DELETE FROM devices WHERE credential=?", (key,))
            return {"revoked": True}
        if action == "complete":
            job, token, result = body["id"], body["token"], body["result"]
            if not (isinstance(job, str) and re.fullmatch("[a-f0-9]{32}", job)
                    and isinstance(token, str) and re.fullmatch("[a-f0-9]{64}", token)
                    and isinstance(result, dict) and set(result) == {"count", "minimum_bp", "maximum_bp", "sum_bp", "positive"}
                    and all(type(v) is int and abs(v) <= 320000 for v in result.values())):
                raise Denied(400, "Resultado de velas inválido")
            if not candles.queue.complete(directory, candles.POOL, worker, job, token, result, validate=candles.valid_result):
                raise Denied(409, "La reserva ha caducado o el resultado es incorrecto")
            return {"accepted": True}
        with closing(candles.queue.connect(directory)) as jobs:
            now = time.time()
            row = jobs.execute("""SELECT id,kind,payload,token,lease_until FROM jobs WHERE
                owner=? AND kind=? AND worker=? AND state='running' AND expires>? AND lease_until>?
                ORDER BY created LIMIT 1""", (candles.POOL, candles.KIND, worker, now, now)).fetchone()
        if row:
            job = dict(id=row[0], kind=row[1], payload=json.loads(row[2]), token=row[3], expires=row[4])
        else:
            # HP still drains the same queue; a mobile wake can use any outstanding public bar.
            job = candles.queue.claim(directory, candles.POOL, worker, [candles.KIND], lease=30)
        if job:
            values = job["payload"].get("returns_bp")
            if not (isinstance(values, list) and 1 <= len(values) <= 32
                    and all(type(v) is int and abs(v) <= 10000 for v in values)):
                return {"job": None}
            job["payload"] = {"returns_bp": values}
        return {"job": job}


PAGE_SIZE = 64


def report(directory, after=""):
    if not isinstance(after, str) or (after and not re.fullmatch(r"[a-f0-9]{24}", after)):
        raise Denied(400, "Página de instalaciones inválida")
    now = time.time()
    with registry(directory) as db:
        total = db.execute("SELECT count(*) FROM devices").fetchone()[0]
        devices = db.execute("""SELECT device,family,cores FROM devices WHERE device>?
            ORDER BY device LIMIT ?""", (after, PAGE_SIZE+1)).fetchall()
        more = len(devices) > PAGE_SIZE
        devices = devices[:PAGE_SIZE]
    counts = {}
    with closing(candles.queue.connect(directory)) as jobs, jobs:
        jobs.execute("BEGIN")
        scope = """ FROM jobs WHERE owner=? AND kind=? AND state='completed'
            AND finished BETWEEN ? AND ? AND worker LIKE 'volunteer-%'"""
        args = (candles.POOL, candles.KIND, now-86400, now)
        totals = jobs.execute("SELECT count(*),coalesce(sum(json_extract(result,'$.count')),0)" + scope, args).fetchone()
        if devices:
            workers = [PREFIX + row[0] for row in devices]
            placeholders = ",".join("?" for worker in workers)
            counts = {row[0]: (row[1], row[2], row[3]) for row in jobs.execute(
                "SELECT worker,count(*),sum(json_extract(result,'$.count')),max(finished)" +
                scope + f" AND worker IN ({placeholders}) GROUP BY worker", (*args, *workers))}
    rows = []
    for device, family, cores in devices:
        tasks, samples, latest = counts.get(PREFIX + device, (0, 0, None))
        rows.append(dict(device=device, family=family, reported_cores=cores, verified_tasks_24h=tasks,
                         verified_returns_24h=samples, last_verified_hour=int(latest // 3600)*3600 if latest else None))
    return {"window_hours": 24, "devices": rows, "next_after": devices[-1][0] if more else None,
            "total_devices": total, "total_verified_tasks_24h": totals[0], "total_verified_returns_24h": totals[1]}


def dispatch(app, req, body):
    action = req.path.removeprefix("/api/contributions/")
    directory = app.engine.directory
    if action == "report" and req.method in ("GET", "POST"):
        app.accounts.who(app.getcookie(req, "session"))
        app.budget.take("volunteer-admin", 30)
        if req.method == "POST" and set(body) != {"after"}:
            raise Denied(400, "Página de instalaciones inválida")
        return app.json(report(directory, body.get("after", "")))
    if req.method != "POST" or action not in {"enroll", "claim", "complete", "revoke"}:
        raise Denied(404, "Recurso de aportación desconocido")
    if action == "enroll":
        member = app.getcookie(req, "community")
        if member:
            user = app.community.user(member)
            limit_key = "member-" + str(user["id"])
        else:
            app.accounts.who(app.getcookie(req, "session"))
            limit_key = "owner"
        app.budget.take("volunteer-enroll-" + limit_key, 8)
        return app.json(enroll(directory, body))
    # Apply a finite common bucket before parsing credentials or opening a database.
    app.budget.take("volunteer-work", 600)
    return app.json(perform(directory, action, body))
