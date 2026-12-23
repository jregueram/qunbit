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
from backend import mobile_capacity, research_pool as research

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
        db.execute(mobile_capacity.SCHEMA)
        db.execute("CREATE TABLE IF NOT EXISTS volunteer_contacts(worker TEXT PRIMARY KEY,seen REAL NOT NULL)")
        db.execute("""CREATE TABLE IF NOT EXISTS work_limits(
            worker TEXT PRIMARY KEY,hourly INTEGER NOT NULL,model INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS work_starts(
            job TEXT PRIMARY KEY,worker TEXT NOT NULL,started REAL NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS work_starts_by_worker ON work_starts(worker,started)")
        # Serialize a claim/receipt with revocation. The work queue is a separate database.
        db.execute("BEGIN IMMEDIATE")
        yield db


def contact(db,worker):
    now=time.time()
    db.execute("""INSERT INTO volunteer_contacts VALUES(?,?) ON CONFLICT(worker)
        DO UPDATE SET seen=excluded.seen WHERE volunteer_contacts.seen<=excluded.seen-10""",(worker,now))


def enroll(directory, body):
    if set(body)-{"capacity"} != {"credential", "family", "cores", "consent"} or body["consent"] is not True:
        raise Denied(400, "Confirma la aportación voluntaria en este dispositivo")
    key = digest(body["credential"])
    family, cores = body["family"], body["cores"]
    if not isinstance(family, str) or family not in FAMILIES or not isinstance(cores, str) or cores not in CORES:
        raise Denied(400, "Familia o capacidad de dispositivo inválida")
    with registry(directory) as db:
        row = db.execute("SELECT device,family FROM devices WHERE credential=?", (key,)).fetchone()
        if row is None:
            device = secrets.token_hex(12)
            db.execute("INSERT INTO devices VALUES (?,?,?,?)", (key, device, family, cores))
        else:
            device = row[0]
            if row[1] != family:
                raise Denied(400,"La familia de esta instalación no puede cambiar.")
        profile=mobile_capacity.normalize(body.get("capacity"))
        runtime=profile.get("runtime_id")
        if runtime is not None and ((family in ("iphone","ipad")) != (runtime==mobile_capacity.IOS_RUNTIME)):
            raise Denied(400,"La familia del dispositivo no coincide con el runtime.")
        mobile_capacity.save(db,PREFIX+device,profile)
        contact(db,PREFIX+device)
    return {"enrolled": True, "device": device}


def public_totals(directory,worker=None,*,now=None):
    """Only accepted public receipts; no account IDs, device list or private task data."""
    from backend.pool_resources import DIRECTION
    now=time.time() if now is None else now
    empty=dict(tasks=0,numerical_tasks=0,returns=0,forecasts=0)
    result=dict(window_hours=24,as_of=now,global_total=dict(empty),mine=dict(empty) if worker else None)
    path=Path(directory)/candles.queue.FILE
    if not path.is_file():return result
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as jobs:
        jobs.execute("PRAGMA query_only=ON")
        jobs.execute("BEGIN")
        scope=""" FROM jobs WHERE owner=? AND kind IN (?,?,?,?) AND state='completed'
            AND finished BETWEEN ? AND ?"""
        args=(candles.POOL,candles.KIND,DIRECTION,candles.history.KIND,research.NEWS,now-86400,now)
        def counts(extra="",params=()):
            rows=jobs.execute("""SELECT kind,count(*),
                coalesce(sum(CASE WHEN kind=? THEN json_extract(result,'$.count') ELSE 0 END),0)"""
                +scope+extra+" GROUP BY kind",(candles.KIND,*args,*params)).fetchall()
            out=dict(empty)
            for kind,n,returns in rows:
                out["tasks"]+=n
                if kind==candles.KIND:
                    out.update(numerical_tasks=n,returns=returns)
                elif kind==DIRECTION:
                    out["forecasts"]=n
                else:
                    out["research_tasks"]=out.get("research_tasks",0)+n
            return out
        result["global_total"]=counts()
        if worker:result["mine"]=counts(" AND worker=?",(worker,))
    return result


def perform(directory, action, body):
    fields={"credential","id","token","result"} if action=="complete" else {"credential"}
    if action=="claim" and "capacity" in body:
        fields.add("capacity")
    dedicated = action=="claim" and body.get("research_v1") is True
    if dedicated:
        fields.add("research_v1")
        if "limits" not in body:
            raise Denied(400,"Se necesita un límite para el modo dedicado.")
    limits=body.get("limits")
    if action=="claim" and "limits" in body:
        fields.add("limits")
        if (not isinstance(limits,dict) or set(limits)!={"hourly","model"} or
                type(limits["hourly"]) is not int or not 0<=limits["hourly"]<=(research.MAX_RATE if dedicated else 60) or type(limits["model"]) is not bool):
            raise Denied(400,"Límite de aportación inválido")
    if set(body)!=fields:
        raise Denied(400,"Campos de trabajo invalidos")
    key=digest(body["credential"])
    profile=mobile_capacity.normalize(body.get("capacity")) if action=="claim" else None
    with registry(directory) as db:
        row=db.execute("SELECT device,family FROM devices WHERE credential=?",(key,)).fetchone()
        if row is None:
            if action=="revoke":
                return {"revoked":True}
            raise Denied(401,"Instalacion sin autorizacion")
        worker=PREFIX+row[0]
        if action=="revoke":
            candles.revoke_public(directory,worker)
            db.execute("DELETE FROM volunteer_contacts WHERE worker=?",(worker,))
            db.execute("DELETE FROM work_limits WHERE worker=?",(worker,))
            db.execute("DELETE FROM work_starts WHERE worker=?",(worker,))
            db.execute("DELETE FROM mobile_capacity_profiles WHERE worker=?",(worker,))
            db.execute("DELETE FROM devices WHERE credential=?",(key,))
            return {"revoked":True}
        if action=="stats":
            contact(db,worker)
            return public_totals(directory,worker)
        if action=="complete":
            job,token,result=body["id"],body["token"],body["result"]
            if not (isinstance(job,str) and re.fullmatch("[a-f0-9]{32}",job)
                    and isinstance(token,str) and re.fullmatch("[a-f0-9]{64}",token)
                    and isinstance(result,dict)):
                raise Denied(400,"Resultado de datos publicos invalido")
            if not candles.complete_public(directory,worker,job,token,result):
                raise Denied(409,"La reserva ha caducado o el resultado es incorrecto")
            contact(db,worker)
            return {"accepted":True}
        contact(db,worker)
        runtime=profile.get("runtime_id")
        if runtime is not None and ((row[1] in ("iphone","ipad")) != (runtime==mobile_capacity.IOS_RUNTIME)):
            raise Denied(400,"La familia del dispositivo no coincide con el runtime.")
        if dedicated and (row[1] != "web" or limits["model"]):
            raise Denied(400,"El modo dedicado requiere el cliente web sin modelo.")
        mobile_capacity.save(db,worker,profile)
        if limits is not None:
            db.execute("INSERT OR REPLACE INTO work_limits VALUES(?,?,?)",(worker,limits["hourly"],int(limits["model"])))
        pref=db.execute("SELECT hourly,model FROM work_limits WHERE worker=?",(worker,)).fetchone()
        now=time.time()
        db.execute("DELETE FROM work_starts WHERE started<=?",(now-3600,))
        if pref and db.execute("SELECT count(*) FROM work_starts WHERE worker=?",(worker,)).fetchone()[0]>=pref[0]:
            return {"job":None,"reason":"hourly_limit"}
        if pref and not pref[1]:
            profile=dict(mobile_capacity.basic(),cpu_class=profile["cpu_class"])
        if dedicated:
            profile["research_v1"] = True
        job=candles.claim_public(directory,worker,profile)
        if job:db.execute("INSERT OR IGNORE INTO work_starts VALUES(?,?,?)",(job["id"],worker,now))
        return {"job":job}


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
        capacities={device:mobile_capacity.get(db,PREFIX+device,now) for device,_,_ in devices}
    counts = {}
    with closing(candles.queue.connect(directory)) as jobs, jobs:
        jobs.execute("BEGIN")
        scope = """ FROM jobs WHERE owner=? AND kind IN (?,?,?,?) AND state='completed'
            AND finished BETWEEN ? AND ? AND worker LIKE 'volunteer-%'"""
        args = (candles.POOL, candles.KIND, 'public_direction_5m_v1', candles.history.KIND, research.NEWS, now-86400, now)
        totals = jobs.execute("SELECT count(*),coalesce(sum(json_extract(result,'$.count')),0)" + scope, args).fetchone()
        if devices:
            workers = [PREFIX + row[0] for row in devices]
            placeholders = ",".join("?" for worker in workers)
            counts = {row[0]: (row[1], row[2], row[3]) for row in jobs.execute(
                "SELECT worker,count(*),coalesce(sum(json_extract(result,'$.count')),0),max(finished)" +
                scope + f" AND worker IN ({placeholders}) GROUP BY worker", (*args, *workers))}
    rows = []
    for device, family, cores in devices:
        tasks, samples, latest = counts.get(PREFIX + device, (0, 0, None))
        rows.append(dict(device=device, capacity=capacities[device], family=family, reported_cores=cores, verified_tasks_24h=tasks,
                         verified_returns_24h=samples, last_verified_hour=int(latest // 3600)*3600 if latest else None))
    from backend.pool_resources import snapshot
    from backend.station import snapshot as station_status
    return {"station":station_status(directory),"research":research.snapshot(directory, candles.POOL, now),
            "public_compute":public_totals(directory,now=now),"pool":snapshot(directory,now),"window_hours": 24, "devices": rows, "next_after": devices[-1][0] if more else None,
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
    if action=="totals" and req.method=="GET":
        member=app.getcookie(req,"community")
        if member:app.community.user(member)
        else:app.accounts.who(app.getcookie(req,"session"))
        app.budget.take("volunteer-totals",120)
        return app.json(public_totals(directory))
    if req.method != "POST" or action not in {"enroll", "claim", "complete", "revoke", "stats"}:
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
