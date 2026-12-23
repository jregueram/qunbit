"""Private owner specialists. Reports only, never an order or a committee vote."""
from contextlib import closing
from datetime import datetime
import json
import logging
from pathlib import Path
import secrets
import sqlite3
import threading
import time
import zlib

from scripts import specialist_kernel as kernel
from backend.identity import Denied

LOG=logging.getLogger(__name__)
DB="specialist-batches.sqlite3"
OWNER="dedicated-specialist.json"
AGE=135
TTL=36
DELAY=46
LOCK=threading.Lock()
LAST={}
STANDARD_KEYS=("market","account","news","financial","policy","performance","queue","replica","recovery")
DDL="""CREATE TABLE IF NOT EXISTS batches(
 id TEXT PRIMARY KEY,cycle TEXT NOT NULL,created REAL NOT NULL,expires REAL NOT NULL,
 packet TEXT NOT NULL,node TEXT,assigned REAL,token TEXT,parts INTEGER,fragments TEXT,
 result TEXT,executor TEXT,verified REAL,proof TEXT,used REAL,usage TEXT,failed TEXT);
 CREATE INDEX IF NOT EXISTS batch_age ON batches(created);
 CREATE TABLE IF NOT EXISTS consumers(job TEXT,consumer TEXT,first_at REAL,PRIMARY KEY(job,consumer))"""


def connect(root):
    db=sqlite3.connect(Path(root)/DB,timeout=1)
    db.row_factory=sqlite3.Row
    db.executescript(DDL)
    return db


def permitted(root):
    try:
        item=json.loads((Path(root)/OWNER).read_bytes())
        if item.get("version")==kernel.VERSION and item.get("enabled") is True:
            return item["node"]
    except (OSError,TypeError,ValueError,KeyError,AttributeError):
        pass


def stage(root,cycle,active,state,data,at):
    """Called after a successful native cycle. Freeze references, never wait for the node."""
    if (not state.get("native_portfolio") or state.get("reference")!="USD"
            or state.get("mode")!="paper" or not cycle.isdecimal()):
        return
    with LOCK:
        t=time.monotonic()
        if t-LAST.get(root,-1e9)<DELAY:return
        LAST[root]=t
    # Do not hand a reference to an authority, broker session or registry to the worker.
    facts={k:state.get(k) for k in ("native_portfolio","asof","cycle","mode","reference","native_market_bars","native_market_pair")}
    facts["_native_ops"]={k:data[k].data for k in ("health","storage") if k in data}
    facts["_native_ops"]["at"]=at
    subset={k:data[k] for k in STANDARD_KEYS if k in data}
    threading.Thread(target=produce,args=(root,cycle,sorted(active),facts,subset,at),
                     name="qunbit-specialist-export",daemon=True).start()


def prepare(root,cycle,active,state,data,at):
    from agents import native_model_evidence,native_market_evidence,native_trade_evidence
    cutoff=datetime.fromisoformat(at).timestamp()
    if state.get("asof"):
        cutoff=min(cutoff,datetime.fromisoformat(state["asof"]).timestamp())
    packet=dict(version=kernel.VERSION,cycle=cycle,at=at,cutoff=cutoff,roles=active,standard={})
    from agents.analysts import FUNCTIONS
    needed={k for role in kernel.STANDARD if role in active for k in FUNCTIONS[role][0]}
    for key in STANDARD_KEYS:
        if key not in needed or key not in data:continue
        e=data[key]
        value=e.data
        source=e.source
        if key=="account":
            source="Cartera simulada en USD"
        if key=="queue":
            value=[dict({k:job[k] for k in ("status","available","expires","now")},id=str(i))
                   for i,job in enumerate(value)]
        if key=="market":
            value=dict(history={k:v[-6:] for k,v in value["history"].items()})
        packet["standard"][key]=dict(data=value,source=source,kind=e.kind,
            data_at=e.observed_at or at,quality=e.quality or e.kind)
    for name,module in (("models",native_model_evidence),("market",native_market_evidence),
                        ("trades",native_trade_evidence)):
        if not set(active).intersection(kernel.GROUPS[name]):continue
        try:
            when=datetime.fromisoformat(at).timestamp() if name=="models" else cutoff
            packet[name]=module.extract(Path(root),state,when)
        except Exception as exc:
            LOG.warning("Native specialist group %s unavailable: %s",name,type(exc).__name__)
    return packet


def produce(root,cycle,active,state,data,at):
    try:
        packet=prepare(root,cycle,active,state,data,at)
        payload=kernel.pack(packet)
        job=kernel.digest(packet)
        now=time.time()
        if now-packet["cutoff"]>60:return
        with closing(connect(root)) as db,db:
            db.execute("""INSERT OR IGNORE INTO batches(id,cycle,created,expires,packet)
                    VALUES(?,?,?,?,?)""",(job,cycle,now,now+TTL,payload))
            # Keep permanent receipts. Only discard chunks of already assembled results.
            db.execute("UPDATE batches SET fragments=NULL,token=NULL WHERE verified IS NOT NULL AND token IS NOT NULL")
        recover(root,now)
    except Exception as exc:
        LOG.warning("Native specialist capture deferred: %s",type(exc).__name__)


def finish(db,row,result,executor,usage,now):
    proof=kernel.digest([row["id"],row["node"],executor,result,usage,now])
    return db.execute("""UPDATE batches SET result=?,executor=?,verified=?,proof=?,usage=?,fragments=NULL,token=NULL
                WHERE id=? AND verified IS NULL""",(kernel.pack(result),executor,now,proof,
                    kernel.encode(usage).decode(),row["id"])).rowcount


def recover(root,now):
    if not (Path(root)/DB).is_file():return
    with closing(connect(root)) as db:
        rows=db.execute("""SELECT * FROM batches WHERE verified IS NULL AND expires<=? AND created>?
              ORDER BY created DESC LIMIT 3""",(now,now-AGE)).fetchall()
        for row in rows:
            p=kernel.unpack(row["packet"])
            if kernel.digest(p)!=row["id"] or p["cycle"]!=row["cycle"]:continue
            start=time.perf_counter()
            out=kernel.calculate(p)
            with db:finish(db,row,out,"ZBook",dict(ms=round((time.perf_counter()-start)*1000,3)),now)


def exchange(root,action,body,at=None):
    """Additional capability restricted to the pinned private Linux installation."""
    from backend import cluster_compute as cc
    if set(body)!={"specialists","credential"} or not isinstance(body["specialists"],dict):
        raise Denied(400,"Solicitud no válida")
    now=at if at is not None else time.time()
    pin=permitted(root)
    if not pin:raise Denied(403,"Auxiliar sin vinculación privada")
    with closing(sqlite3.connect((Path(root)/cc.DB).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        node=db.execute("""SELECT slots,seen,capacity FROM nodes WHERE id=? AND state='active'
            AND profile='dedicated' AND credential=?""",(pin,cc.digest(body["credential"]))).fetchone()
    if not node:raise Denied(403,"Nodo sin permiso para especialistas")
    cap=json.loads(node[2])
    if not (0<=now-node[1]<25 and node[0]>0 and cap.get("protocol")==2 and cap.get("os")=="Linux"
            and cap.get("free_mib",0)>=768 and cap.get("plugged") is True
            and type(cap.get("temp_c")) is int and 0<=cap["temp_c"]<78):
        return dict(job=None,reason="capacity")
    item=body["specialists"]
    if item.get("version")!=kernel.VERSION:raise Denied(409,"Actualización requerida")
    if not (Path(root)/DB).is_file():return dict(job=None)
    with closing(connect(root)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        if action=="claim":
            row=db.execute("""SELECT * FROM batches WHERE verified IS NULL AND token IS NULL
              AND expires>? AND created<=? ORDER BY created DESC LIMIT 1""",(now+9,now)).fetchone()
            if not row or len(row["packet"])>120000:return dict(job=None)
            token=secrets.token_hex(24)
            db.execute("UPDATE batches SET node=?,assigned=?,token=? WHERE id=?",
                       (pin,now,kernel.digest(token),row["id"]))
            return dict(job=row["id"],packet=row["packet"],token=token,cycle=row["cycle"])
        if action!="complete":raise Denied(400,"Acción no válida")
        idx,size,part=item.get("index"),item.get("count"),item.get("chunk")
        if (type(idx) is not int or type(size) is not int or not 0<=idx<size<=20
                or not isinstance(part,str) or not 1<=len(part)<=6000 or not isinstance(item.get("job"),str)
                or not isinstance(item.get("token"),str)):
            raise Denied(400,"Fragmento no válido")
        row=db.execute("""SELECT * FROM batches WHERE id=? AND node=? AND token=? AND assigned<=?
               AND expires>? AND verified IS NULL AND failed IS NULL""",
               (item["job"],pin,kernel.digest(item["token"]),now,now)).fetchone()
        if not row:raise Denied(409,"Reserva expirada")
        fragments=json.loads(row["fragments"] or "[]")
        if len(fragments)!=idx or row["parts"] not in (None,size):
            raise Denied(409,"Lote desordenado")
        fragments.append(part)
        if idx+1<size:
            db.execute("UPDATE batches SET fragments=?,parts=? WHERE id=?",(json.dumps(fragments),size,row["id"]))
            return dict(part=idx)
        try:
            claims=kernel.unpack("".join(fragments))
            packet=kernel.unpack(row["packet"])
            usage=item["usage"]
            if (kernel.digest(packet)!=row["id"] or packet["cycle"]!=row["cycle"]
                 or kernel.digest(claims)!=kernel.digest(kernel.calculate(packet))
                 or not isinstance(usage,dict) or set(usage)!={"ms","cpu_us","at","rss_kib"}
                 or not all(type(x) in (float,int) and 0<=x<1e12 for x in usage.values())):
                raise ValueError("independent replay")
        except (ValueError,KeyError,TypeError,zlib.error,OverflowError,RecursionError) as exc:
            db.execute("UPDATE batches SET failed=? WHERE id=?",(type(exc).__name__,row["id"]))
            return dict(accepted=False)
        done=at if at is not None else time.time()
        if done>=row["expires"]:return dict(accepted=False)
        return dict(accepted=bool(finish(db,row,claims,"EliteBook",usage,done)),proof=kernel.digest(claims))


def latest(root,now=None):
    now=now or time.time()
    if not (Path(root)/DB).is_file():return None
    try:
        with closing(sqlite3.connect((Path(root)/DB).resolve().as_uri()+"?mode=ro",uri=True,timeout=.1)) as db:
            db.row_factory=sqlite3.Row
            row=db.execute("""SELECT * FROM batches WHERE created BETWEEN ? AND ? AND verified<=?
                     ORDER BY created DESC LIMIT 1""",(now-AGE,now,now)).fetchone()
        if row:
            result=kernel.unpack(row["result"])
            usage=json.loads(row["usage"])
            if kernel.digest([row["id"],row["node"],row["executor"],result,usage,row["verified"]])!=row["proof"]:
                return None
            p=kernel.unpack(row["packet"])
            if (kernel.digest(p)!=row["id"] or p["version"]!=kernel.VERSION or not 0<=now-p["cutoff"]<=AGE
                    or p["cycle"]!=row["cycle"] or not row["cycle"].isdecimal()):return None
            return dict(job=row["id"],cycle=row["cycle"],at=p["at"],executor=row["executor"],usage=usage,
                        verified=row["verified"],proof=row["proof"],reports=result)
    except (OSError,ValueError,sqlite3.Error,TypeError,KeyError,zlib.error):
        return None


def used(root,batch,consumer="role_receipts"):
    if not batch:return
    try:
        with closing(sqlite3.connect(Path(root)/DB,timeout=.08)) as db,db:
            now=time.time()
            db.execute("""INSERT OR IGNORE INTO consumers SELECT id,?,? FROM batches
                        WHERE id=? AND proof=? AND verified IS NOT NULL""",
                       (consumer,now,batch["job"],batch["proof"]))
            db.execute("UPDATE batches SET used=? WHERE id=? AND proof=? AND used IS NULL",
                       (now,batch["job"],batch["proof"]))
    except sqlite3.Error:pass

