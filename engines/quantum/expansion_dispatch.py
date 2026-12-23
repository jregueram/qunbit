"""Durable reservations for additional research routes. The order engine never reads this ledger."""
from contextlib import closing
from hashlib import sha256
from importlib import import_module
import json
import math
from pathlib import Path
import sqlite3
import time

FAMILIES = ("expansion_photonic_optimization","expansion_europe","expansion_gateways","expansion_installed")
DB = "qpu-expansion.sqlite3"
ACTIVE = ("dispatching","uncertain","submitted")
SCHEMA = """
CREATE TABLE IF NOT EXISTS experiments(
 id TEXT PRIMARY KEY, problem_hash TEXT NOT NULL, created REAL NOT NULL, cutoff REAL NOT NULL, deadline REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reservations(
 id TEXT PRIMARY KEY, experiment TEXT NOT NULL REFERENCES experiments(id), route TEXT NOT NULL, replica INTEGER NOT NULL,
 problem_hash TEXT NOT NULL, prepared_hash TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL,
 deadline REAL NOT NULL, pool TEXT NOT NULL, allocation_id TEXT NOT NULL, unit TEXT NOT NULL, units REAL NOT NULL,
 physical_id TEXT NOT NULL, mode TEXT NOT NULL, rights_research INTEGER NOT NULL, remote_id TEXT,
 received REAL, receipt TEXT, reason TEXT, UNIQUE(experiment,route,replica));
CREATE UNIQUE INDEX IF NOT EXISTS external_identity ON reservations(route,remote_id) WHERE remote_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS shared_allowance ON reservations(pool,allocation_id,unit);
CREATE TABLE IF NOT EXISTS route_controls(route TEXT PRIMARY KEY,enabled INTEGER NOT NULL,changed REAL NOT NULL);
CREATE TABLE IF NOT EXISTS local_checks(route TEXT PRIMARY KEY, checked REAL NOT NULL, prepared TEXT NOT NULL);
"""


def encode(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False)


def digest(value):
    return sha256(encode(value).encode()).hexdigest()


def connect(directory):
    db=sqlite3.connect(Path(directory)/DB,timeout=5)
    db.row_factory=sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(SCHEMA)
    return db


def catalog():
    routes={}
    for name in FAMILIES:
        module=import_module("engines.quantum."+name)
        for slug,row in module.ROUTES.items():
            if slug in routes:
                raise ValueError("Ruta duplicada: "+slug)
            routes[slug]=(module,row)
    return routes


def finite(value):
    return type(value) in (int,float) and math.isfinite(value)


def grant_valid(g,now,route):
    if not isinstance(g,dict):
        return False
    return (all(g.get(k) is True for k in ("authorized","zero_cost_ceiling","disclosure_permitted","rights_research"))
            and all(isinstance(g.get(k),str) and 0<len(g[k])<=240
                    for k in ("pool","allocation_id","unit","physical_id","mode"))
            and g["pool"]==route["pool"] and g["unit"]==route["unit"]
            and g["mode"] in ("physical","hybrid","emulator")
            and all(finite(g.get(k)) for k in ("remaining","units","expires"))
            and 0<g["units"]<=g["remaining"] and g["expires"]>now)


def control(directory,route,enabled):
    if route not in catalog() or type(enabled) is not bool:
        raise ValueError("Ruta o estado desconocido")
    with closing(connect(directory)) as db,db:
        db.execute("""INSERT INTO route_controls VALUES(?,?,?) ON CONFLICT(route)
            DO UPDATE SET enabled=excluded.enabled,changed=excluded.changed""",(route,int(enabled),time.time()))


def context(row,directory):
    return dict(directory=str(Path(directory).resolve()),experiment=row["experiment"],route=row["route"],
                replica=row["replica"],idempotency_key=row["id"],allocation_id=row["allocation_id"],
                pool=row["pool"],unit=row["unit"],units=row["units"],physical_id=row["physical_id"],
                deadline=row["deadline"],mode=row["mode"])


def view(row):
    return dict(id=row["id"],experiment=row["experiment"],route=row["route"],replica=row["replica"],
                state=row["state"],remote_id=row["remote_id"],received=row["received"],reason=row["reason"])


def dispatch(directory,route,case,*,experiment,deadline,replica=0,adapter=None,now_fn=time.time):
    """Reserve in a single write transaction; an ambiguous send is never retried."""
    if not isinstance(experiment,str) or not 0<len(experiment)<=200 or type(replica) is not int or replica<0:
        raise ValueError("Identidad de experimento no válida")
    module,meta=catalog()[route] if adapter is None else (adapter,adapter.ROUTES[route])
    now=now_fn()
    if not finite(deadline):
        raise ValueError("Vencimiento no válido")
    key=digest([experiment,route,replica])
    problem=digest(case)
    with closing(connect(directory)) as db:
        existing=db.execute("SELECT * FROM reservations WHERE id=?",(key,)).fetchone()
        if existing:
            if existing["problem_hash"]!=problem or existing["deadline"]!=deadline:
                raise ValueError("La réplica ya pertenece a otras condiciones")
            return view(existing)
        if db.execute("SELECT 1 FROM route_controls WHERE route=? AND enabled=0",(route,)).fetchone():
            return dict(state="disabled",route=route)
    if deadline<=now:
        return dict(state="expired",route=route)
    prepared=module.prepare(route,case)
    if prepared.get("hardware_executed") is not False:
        raise ValueError("La preparación debe ser local")
    if not callable(getattr(module,"admission",None)):
        return dict(state="pending_access",route=route,reason=meta["blocker"])
    grant=module.admission(route,prepared,directory,now)
    if not grant_valid(grant,now,meta):
        return dict(state="pending_access",route=route,reason=str((grant or {}).get("reason") or meta["blocker"])[:350])
    now=now_fn()
    cutoff=case.get("cutoff",now) if isinstance(case,dict) else now
    if not finite(cutoff) or not cutoff<=now<min(deadline,grant["expires"]):
        return dict(state="expired",route=route)
    with closing(connect(directory)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        existing=db.execute("SELECT * FROM reservations WHERE id=?",(key,)).fetchone()
        if existing:
            if existing["problem_hash"]!=problem or existing["deadline"]!=deadline:raise ValueError("Conflicto de réplica")
            return view(existing)
        if db.execute("SELECT 1 FROM route_controls WHERE route=? AND enabled=0",(route,)).fetchone():
            return dict(state="disabled",route=route)
        db.execute("INSERT OR IGNORE INTO experiments VALUES(?,?,?,?,?)",(experiment,problem,now,cutoff,deadline))
        previous=db.execute("SELECT problem_hash,deadline FROM experiments WHERE id=?",(experiment,)).fetchone()
        if tuple(previous)!=(problem,deadline):
            raise ValueError("No se puede redefinir un experimento")
        twin=db.execute("""SELECT id,route FROM reservations WHERE experiment=? AND replica=? AND mode=?
            AND physical_id=? AND route<>? AND state<>'cancelled_before_send'""",(experiment,replica,grant["mode"],grant["physical_id"],route)).fetchone()
        if twin:
            return dict(state="same_hardware_reserved",route=route,id=twin["id"],original_route=twin["route"])
        held=db.execute("""SELECT coalesce(sum(units),0) FROM reservations
            WHERE pool=? AND allocation_id=? AND unit=? AND state<>'cancelled_before_send'""",(grant["pool"],grant["allocation_id"],grant["unit"])).fetchone()[0]
        if held+grant["units"]>grant["remaining"]:
            return dict(state="quota_reserved",route=route,reason="Saldo ya reservado en la asignación compartida")
        db.execute("""INSERT INTO reservations(id,experiment,route,replica,problem_hash,prepared_hash,state,created,
            deadline,pool,allocation_id,unit,units,physical_id,mode,rights_research)
            VALUES(?,?,?,?,?,?,'dispatching',?,?,?,?,?,?,?,?,1)""",
            (key,experiment,route,replica,problem,digest(prepared),now,deadline,grant["pool"],grant["allocation_id"],
             grant["unit"],grant["units"],grant["physical_id"],grant["mode"]))
        row=db.execute("SELECT * FROM reservations WHERE id=?",(key,)).fetchone()
    with closing(connect(directory)) as db,db:
        disabled=db.execute("SELECT 1 FROM route_controls WHERE route=? AND enabled=0",(route,)).fetchone()
        if disabled or now_fn()>=min(deadline,grant["expires"]):
            db.execute("UPDATE reservations SET state='cancelled_before_send',reason=? WHERE id=?",
                       ("route_disabled" if disabled else "expired",key))
            return view(db.execute("SELECT * FROM reservations WHERE id=?",(key,)).fetchone())
    try:
        external=module.submit(route,prepared,context(row,directory))
        if not isinstance(external,str) or not 0<len(external)<=400 or not external.isprintable():
            raise ValueError("Respuesta ambigua")
    except Exception as exc:
        with closing(connect(directory)) as db,db:
            db.execute("UPDATE reservations SET state='uncertain',reason=? WHERE id=? AND remote_id IS NULL",
                       (type(exc).__name__,key))
        return dict(id=key,state="uncertain",route=route)
    return attach(directory,key,external)


def attach(directory,key,external):
    if not isinstance(external,str) or not 0<len(external)<=400 or not external.isprintable():
        raise ValueError("Identificador remoto no válido")
    with closing(connect(directory)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        row=db.execute("SELECT * FROM reservations WHERE id=?",(key,)).fetchone()
        if not row or row["remote_id"] not in (None,external):
            raise ValueError("Identidad remota distinta de la reserva")
        if row["state"] in ACTIVE:
            db.execute("UPDATE reservations SET remote_id=?,state='submitted',reason=NULL WHERE id=?",(external,key))
        return view(db.execute("SELECT * FROM reservations WHERE id=?",(key,)).fetchone())


def poll(directory,key,*,adapter=None,now_fn=time.time):
    with closing(connect(directory)) as db:
        row=db.execute("SELECT * FROM reservations WHERE id=?",(key,)).fetchone()
    if not row:raise ValueError("Reserva desconocida")
    if row["state"] not in ACTIVE:return view(row)
    module=adapter or catalog()[row["route"]][0]
    req=context(row,directory)
    remote=row["remote_id"]
    if remote is None:
        reconcile=getattr(module,"reconcile",None)
        remote=reconcile(row["route"],key,req) if reconcile else None
        if not remote:return view(row)
        attach(directory,key,remote)
    receipt=module.retrieve(row["route"],remote,req)
    if not isinstance(receipt,dict):raise ValueError("Recibo no válido")
    received=now_fn()
    if receipt.get("status") not in ("completed","failed"):
        return dict(id=key,route=row["route"],state="submitted",remote_id=remote)
    if receipt.get("status")=="failed":
        state="failed"
    else:
        if (receipt.get("provider_id")!=remote or receipt.get("physical_id")!=row["physical_id"]
            or receipt.get("mode")!=row["mode"] or not isinstance(receipt.get("result"),dict)
            or received<row["created"]):
            raise ValueError("El recibo no acredita esta reserva y su identidad")
        for field in ("shots_requested","shots_returned","shots_accepted"):
            if field in receipt and receipt[field] is not None and (type(receipt[field]) is not int or receipt[field]<0):
                raise ValueError("Muestras inválidas")
        counts=[receipt.get(k) for k in ("shots_requested","shots_returned","shots_accepted")]
        if all(x is not None for x in counts) and not counts[2]<=counts[1]<=counts[0]:
            raise ValueError("Conteos incompatibles")
        state="late" if received>row["deadline"] else "completed"
    with closing(connect(directory)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        if any(receipt.get(f) not in (None,0) for f in ("cost_chf","cost_eur","cost_usd")):
            state="cost_incident"
            db.execute("INSERT OR REPLACE INTO route_controls VALUES(?,0,?)",(row["route"],received))
        db.execute("""UPDATE reservations SET state=?,receipt=?,received=?,reason=NULL
            WHERE id=? AND remote_id=? AND receipt IS NULL""",(state,encode(receipt),received,key,remote))
        return view(db.execute("SELECT * FROM reservations WHERE id=?",(key,)).fetchone())
