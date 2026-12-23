"""Owner-approved auxiliary nodes. Uses Qunbit's existing public-work queue.
Public work excludes portfolio data. The separate specialist exchange requires
explicit pinning to the owner's dedicated node. No orders, account secrets or
private model weights cross this API.
"""
from contextlib import closing, contextmanager
from hashlib import sha256
import hmac
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time

from backend.identity import Denied
from backend import cooperative_compute as public
from backend import research_pool as research
from backend import compute_orchestrator as orch
from scripts import risk_kernel as lab

DB = "dedicated-compute.sqlite3"
KINDS = [public.KIND, public.history.KIND, research.NEWS]
PROFILES = {"dedicated", "balanced", "mobile"}
MAX_SLOTS = 8
LEASE = 30

def digest(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise Denied(401, "Credencial de nodo no valida")
    return sha256(value.encode("ascii")).hexdigest()

@contextmanager
def registry(directory):
    with closing(sqlite3.connect(Path(directory)/DB, timeout=2)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS pairing(
            code TEXT PRIMARY KEY, profile TEXT NOT NULL, expires REAL NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS nodes(
            id TEXT PRIMARY KEY, credential TEXT UNIQUE NOT NULL, label TEXT NOT NULL,
            profile TEXT NOT NULL, state TEXT NOT NULL, seen REAL NOT NULL,
            capacity TEXT NOT NULL DEFAULT '{}', slots INTEGER NOT NULL DEFAULT 0,
            accepted INTEGER NOT NULL DEFAULT 0)""")
        orch.setup(db)
        db.execute("BEGIN IMMEDIATE")
        orch.migrate(db)
        yield db

def pair(directory, profile):
    if profile not in PROFILES:
        raise Denied(400, "Perfil no valido")
    code = secrets.token_hex(32)
    with registry(directory) as db:
        db.execute("DELETE FROM pairing WHERE expires<=?", (time.time(),))
        db.execute("INSERT INTO pairing VALUES(?,?,?)", (digest(code),profile,time.time()+300))
    return {"code":code,"expires_in":300,"profile":profile}

def enroll(directory, body):
    if set(body)!={"code","credential","label"}:
        raise Denied(400,"Alta incompleta")
    label = body["label"]
    if not isinstance(label,str) or not 1<=len(label)<=60 or any(ord(c)<32 for c in label):
        raise Denied(400,"Nombre no valido")
    key = digest(body["credential"])
    with registry(directory) as db:
        row = db.execute("SELECT id,profile,state FROM nodes WHERE credential=?",(key,)).fetchone()
        if row:
            if row["state"]=="revoked":
                raise Denied(401,"Nodo revocado")
            return {"id":row["id"],"profile":row["profile"]}
        grant = db.execute("SELECT profile FROM pairing WHERE code=? AND expires>?",
                           (digest(body["code"]),time.time())).fetchone()
        if not grant:
            raise Denied(401,"Codigo de emparejamiento caducado o usado")
        node = secrets.token_hex(12)
        db.execute("INSERT INTO nodes(id,credential,label,profile,state,seen) VALUES(?,?,?,?,?,?)",
                   (node,key,label,grant["profile"],"active",time.time()))
        db.execute("DELETE FROM pairing WHERE code=?",(digest(body["code"]),))
        return {"id":node,"profile":grant["profile"]}

def capacity(value):
    required={"threads","free_mib","temp_c","plugged","battery_pct","cpu_pct"}
    optional={"rtt_ms","last_batch_ms","last_batch_jobs","quant_grid_v1","protocol","risk_lab_v1","interactive","refill_v1","os","ram_mib","physical"}
    if not isinstance(value,dict) or not required<=set(value) or set(value)-required-optional:
        raise Denied(400,"Telemetria no valida")
    def integer(key,lo,hi,nullable=False):
        n=value[key]
        return (nullable and n is None) or type(n) is int and lo<=n<=hi
    if not (integer("threads",1,256) and integer("free_mib",0,2097152)
        and integer("temp_c",0,125,True) and integer("battery_pct",0,100,True)
        and integer("cpu_pct",0,100,True)
        and (value["plugged"] is None or type(value["plugged"]) is bool)):
        raise Denied(400,"Telemetria fuera de rango")
    for key,upper in (("rtt_ms",60000),("last_batch_ms",60000),("last_batch_jobs",MAX_SLOTS)):
        if key in value and not integer(key,0,upper,True):
            raise Denied(400,"Muestra de rendimiento no valida")
    if "quant_grid_v1" in value and type(value["quant_grid_v1"]) is not bool:
        raise Denied(400,"Capacidad de investigacion no valida")
    if "protocol" in value and not integer("protocol",2,2):
        raise Denied(400,"Protocolo no valido")
    if any(k in value and type(value[k]) is not bool for k in ("interactive","risk_lab_v1","refill_v1")):
        raise Denied(400,"Compatibilidad no valida")
    if "os" in value and value["os"] not in ("Linux","Windows","Darwin","Android","iOS","other"):
        raise Denied(400,"Plataforma no valida")
    if any(k in value and not integer(k,1,upper) for k,upper in (("ram_mib",2097152),("physical",256))):
        raise Denied(400,"Hardware no valido")
    return value

def slot_budget(profile, metrics, state="active"):
    if state!="active" or metrics["free_mib"]<512:
        return 0
    t=metrics["temp_c"]
    if t is not None and t>=85:
        return 0
    if profile=="mobile":
        if metrics["plugged"] is not True or metrics["battery_pct"] is None or metrics["battery_pct"]<40 or t is None or t>=42:
            return 0
        return 1
    # Dedicated laptops may contribute on battery; reserve the final 10%.
    # Shared and mobile devices retain their original power restrictions.
    if metrics["plugged"] is False and (profile!="dedicated" or metrics["battery_pct"] is None or metrics["battery_pct"]<=10):
        return 0
    limit=min(MAX_SLOTS,metrics["threads"],max(1,(metrics["free_mib"]-256)//256))
    if profile=="balanced":
        limit=min(limit,max(1,metrics["threads"]//2))
        if (metrics["cpu_pct"] or 0)>=75: return 0
    if t is not None and t>=78:
        limit=max(1,limit//2)
    if (metrics.get("rtt_ms") or 0)>=2000 or (metrics.get("last_batch_ms") or 0)>=12000:
        limit=max(1,limit//2)
    return orch.budget(metrics,limit,profile)

def worker_id(node,slot):
    # Existing public verifier requires complete exact history receipts for volunteers.
    return "volunteer-dedicated-"+node+"-"+str(slot)

def release(directory,node):
    # Release only this node's outstanding grants; never rewrite completed receipts.
    with closing(public.queue.connect(directory)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""UPDATE jobs SET state='queued',worker=NULL,token=NULL,lease_until=NULL
            WHERE owner=? AND state='running' AND worker LIKE ?""",
            (public.POOL,"volunteer-dedicated-"+node+"-%"))

def control(directory,node,action):
    if not isinstance(node,str) or not re.fullmatch(r"[a-f0-9]{24}",node) or action not in ("pause","resume","revoke"):
        raise Denied(400,"Control no valido")
    with registry(directory) as db:
        row=db.execute("SELECT state FROM nodes WHERE id=?",(node,)).fetchone()
        if not row or row["state"]=="revoked":
            raise Denied(404,"Nodo no disponible")
        state={"pause":"paused","resume":"active","revoke":"revoked"}[action]
        db.execute("UPDATE nodes SET state=?,slots=0 WHERE id=?",(state,node))
        if state!="active": release(directory,node)
    return {"state":state}

def _lease(db,directory,node,m,now):
    nid=node["id"]
    slots=slot_budget(node["profile"],m,node["state"])
    db.execute("UPDATE nodes SET capacity=?,slots=? WHERE id=?",(json.dumps(m),slots,nid))
    jobs=[]
    # Same scheduler and lease recovery as the ZBook's existing workers.
    for slot in range(slots):
        # Only owner-approved dedicated nodes with the versioned kernel get research grids.
        route=orch.route(node["profile"],m,slot,slots)
        job=public.claim_public(directory,worker_id(nid,slot),route)
        if job:
            orch.offered(db,nid,job,m)
            jobs.append(dict(job,slot=slot))
    return {"jobs":jobs,"slots":slots,"state":node["state"],"profile":node["profile"],
            "counts":orch.counters(db,nid,now),"version":orch.VERSION,
            "refill_v1":node["profile"]=="dedicated" and m.get("protocol")==2,"server_time":now,"poll_seconds":1 if jobs and m.get("quant_grid_v1") is True and (m.get("rtt_ms") or 0)<500 else 2 if jobs else 5}


def work(directory, action, body):
    expected={"credential","capacity"} if action=="claim" else {"credential","results"}
    refill=action=="complete" and "capacity" in body
    if refill:
        expected.add("capacity")
    if set(body)!=expected:
        raise Denied(400,"Campos de nodo no validos")
    with registry(directory) as db:
        node=db.execute("SELECT * FROM nodes WHERE credential=?",(digest(body["credential"]),)).fetchone()
        if not node or node["state"]=="revoked": raise Denied(401,"Nodo no autorizado")
        nid=node["id"]; now=time.time()
        db.execute("UPDATE nodes SET seen=? WHERE id=?",(now,nid))
        if action=="claim":
            m=capacity(body["capacity"])
            return _lease(db,directory,node,m,now)
        if node["state"]!="active": raise Denied(409,"Nodo pausado")
        if refill:
            m=capacity(body["capacity"])
            if node["profile"]!="dedicated" or m.get("protocol")!=2 or m.get("refill_v1") is not True:
                raise Denied(400,"Recarga no negociada")
        results=body["results"]
        if not isinstance(results,list) or not 1<=len(results)<=MAX_SLOTS:
            raise Denied(400,"Lote de resultados no valido")
        receipts=[]
        for item in results:
            if not isinstance(item,dict) or set(item)-{"usage"}!={"slot","id","token","result"} or not isinstance(item.get("result"),dict) or not isinstance(item.get("id"),str) or not isinstance(item.get("token"),str) or not re.fullmatch("[a-f0-9]{64}",item["token"]) or ("usage" in item and not orch.sane_usage(item["usage"])) or type(item["slot"]) is not int or not 0<=item["slot"]<MAX_SLOTS:
                raise Denied(400,"Recibo no valido")
        for item in results:
            slot=item["slot"]; worker=worker_id(nid,slot)
            try:
                if "arms" in item["result"] or "choice" in item["result"]:
                    if node["profile"]!="dedicated" or not public.queue.complete(directory,public.POOL,worker,
                         item["id"],item["token"],item["result"],validate=lab.valid):
                        raise Denied(409,"invalid lab result")
                elif "version" in item["result"]:
                    from backend import quant_research
                    if node["profile"]!="dedicated":raise Denied(403,"Perfil de investigacion no autorizado")
                    quant_research.complete(directory,worker,item["id"],item["token"],item["result"])
                else:
                    public.complete_public(directory,worker,item["id"],item["token"],item["result"])
                proof=orch.accept(db,directory,nid,worker,item)
                receipts.append({"id":item["id"],"accepted":True,"sha256":proof})
            except (Denied,ValueError,TypeError,OverflowError,IndexError,KeyError) as exc:
                orch.reject(db,nid,item,type(exc).__name__)
                receipts.append({"id":item["id"],"accepted":False})
        response={"receipts":receipts}
        if refill and all(r["accepted"] for r in receipts):
            # Always recheck fresh limits. A hot or paused node gets no further leases.
            response["next"]=_lease(db,directory,node,m,time.time())
        return response

def status(directory):
    now=time.time()
    with registry(directory) as db:
        rows=[{k:r[k] for k in ("id","label","profile","state","seen","slots","capacity")} for r in
              db.execute("SELECT * FROM nodes ORDER BY label,id").fetchall()]
        for row in rows:row.update(orch.counters(db,row["id"],now))
    with closing(public.queue.connect(directory)) as jobs:
        counts=jobs.execute("""SELECT worker,count(*) FROM jobs WHERE owner=? AND state='completed'
            AND finished>? AND worker LIKE 'volunteer-dedicated-%' GROUP BY worker""",
            (public.POOL,now-86400)).fetchall()
        pending=jobs.execute("""SELECT state,count(*) FROM jobs WHERE owner=? AND expires>?
             AND state IN ('queued','running') GROUP BY state""",(public.POOL,now)).fetchall()
        local=jobs.execute("""SELECT count(*) FROM jobs WHERE owner=? AND state='completed'
             AND worker='hp' AND finished>?""",(public.POOL,now-86400)).fetchone()[0]
    for row in rows:
        row["capacity"]=json.loads(row["capacity"])
        row["online"]=row["state"]!="revoked" and 0<=now-row["seen"]<=25
        prefix="volunteer-dedicated-"+row["id"]+"-"
        row["verified_24h"]=sum(n for w,n in counts if w.startswith(prefix))
    report={}
    try:
        path=Path(directory)/"quant-grid-report.json"
        if path.is_file() and path.stat().st_size<=256000:
            candidate=json.loads(path.read_bytes())
            if 0<=now-candidate.get("as_of",0)<=90:report=candidate
    except (OSError,ValueError,TypeError):
        pass
    from backend.compute_lab import read_panel
    return {"server_time":now,"authority":"ZBook/Qunbit","auxiliary_required":False,
            "compute_version":orch.VERSION,"intelligence":read_panel(directory,now),
            "nodes":rows,"queue":dict(pending),"local_verified_24h":local,"quant_research":report}

def dispatch(app,req,body):
    action=req.path.removeprefix("/api/cluster/")
    directory=app.engine.directory
    if action in ("status","pair","control"):
        app.accounts.who(app.getcookie(req,"session"))
        app.budget.take("cluster-owner",60)
        if action=="status" and req.method=="GET": return app.json(status(directory))
        if req.method=="POST":
            if action=="pair" and set(body)=={"profile"}: return app.json(pair(directory,body["profile"]))
            if action=="control" and set(body)=={"id","action"}: return app.json(control(directory,body["id"],body["action"]))
        raise Denied(400,"Peticion de control no valida")
    if req.method!="POST": raise Denied(404,"Recurso desconocido")
    if action=="enroll":
        app.budget.take("cluster-enroll",30)
        return app.json(enroll(directory,body))
    if action in ("claim","complete"):
        app.budget.take("cluster-work",240)
        if "specialists" in body:
            from agents.review_bus import exchange
            return app.json(exchange(directory,action,body))
        return app.json(work(directory,action,body))
    raise Denied(404,"Recurso desconocido")
