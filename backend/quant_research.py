"""Qunbit-owned quantitative research; same persistent compute queue, no orders.
Deduplicated public data, fixed hypothesis grid, independent receipt replay.
"""
from contextlib import closing
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
import hashlib
import hmac
import json
import logging
import re
import sqlite3
import threading
import time

from backend.identity import Denied
from backend import cooperative_compute as public
from engines.inference import compute_queue as queue
from scripts import quant_kernel as kernel

LOG=logging.getLogger(__name__)
KIND=kernel.KIND
INDEX="quant-grid-index.sqlite3"
ASSETS=("XBT","ETH","SOL","XRP","ADA","LTC")
PERIODS=(1440,240)
LOCAL_WORKER="hp-quant-research"
MAX_BATCH=48
POLL=5
LOCAL_DELAY=180

def index(directory):
    db=sqlite3.connect(Path(directory)/INDEX,timeout=2)
    db.row_factory=sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS studies(
      id TEXT PRIMARY KEY,digest TEXT NOT NULL,symbol TEXT NOT NULL,minutes INTEGER NOT NULL,
      first INTEGER NOT NULL,last INTEGER NOT NULL,observed REAL NOT NULL,
      source_sha TEXT NOT NULL,family TEXT NOT NULL,created REAL NOT NULL)""")
    db.commit()
    return db

def dataset(directory,symbol,minutes,now):
    path=Path(directory)/"strategy-study"/f"{symbol}-{minutes}.json"
    if not path.is_file() or path.stat().st_size>250000:return None
    f=json.loads(path.read_bytes())
    url=urlsplit(f["url"]);q=parse_qs(url.query)
    if url.scheme!="https" or url.hostname!="api.kraken.com" or url.path!="/0/public/OHLC" or q!={"pair":[symbol+"USD"],"interval":[str(minutes)]}:
        raise ValueError("unexpected source")
    stamp=f["observed"];rows=f["rows"]
    if not isinstance(stamp,(int,float)) or not 0<=now-stamp<=minutes*60*2+1800 or not re.fullmatch(r"[a-f0-9]{64}",f["sha256"]):
        return None
    if not isinstance(rows,list) or not 650<=len(rows)<=720:return None
    dates=[r[0] for r in rows]
    if not all(type(x) is int and x% (minutes*60)==0 for x in dates) or not all(b-a==minutes*60 for a,b in zip(dates,dates[1:])):
        raise ValueError("unaligned data")
    if not 0<=now-dates[-1]-minutes*60<=minutes*60*2+1800 or stamp<dates[-1]+minutes*60:
        return None
    first=Decimal(str(rows[0][4]))
    if not first.is_finite() or first<=0:raise ValueError("invalid price")
    def norm(column):
        result=[]
        for r in rows:
            v=Decimal(str(r[column]))
            if not v.is_finite() or v<=0:raise ValueError("invalid price")
            result.append(int((v/first*1000000).to_integral_value()))
        return result
    o,c=norm(1),norm(4)
    d=kernel.digest(o,c)
    meta=dict(symbol=symbol,minutes=minutes,first=dates[0],last=dates[-1]+minutes*60,
        observed=stamp,source_sha=f["sha256"],digest=d)
    return o,c,meta

def offer(directory,now=None):
    now=time.time() if now is None else now
    tasks=[]
    for minutes in PERIODS:
        for symbol in ASSETS:
            try:ds=dataset(directory,symbol,minutes,now)
            except (OSError,ValueError,TypeError,KeyError,IndexError,InvalidOperation):continue
            if not ds:continue
            o,c,m=ds
            for family in kernel.FAMILIES:
                payload=dict(version=kernel.VERSION,family=family,digest=m["digest"],o=o,c=c)
                if not kernel.admissible(payload) or len(json.dumps(payload))>16000:continue
                ident=hashlib.sha256(json.dumps([KIND,symbol,minutes,m["last"],m["digest"],family],separators=(",",":")).encode()).hexdigest()[:32]
                tasks.append((ident,payload,m))
    if not tasks:return 0
    added=0
    with closing(queue.connect(directory)) as jobs,jobs:
        jobs.execute("BEGIN IMMEDIATE")
        for ident,p,m in tasks[:MAX_BATCH]:
            if jobs.execute("SELECT 1 FROM jobs WHERE id=?",(ident,)).fetchone():continue
            queue.enqueue(jobs,public.POOL,KIND,p,ttl=3600,job_id=ident)
            added+=1
    with closing(index(directory)) as db,db:
        for ident,p,m in tasks[:MAX_BATCH]:
            db.execute("INSERT OR IGNORE INTO studies VALUES(?,?,?,?,?,?,?,?,?,?)",
                (ident,m["digest"],m["symbol"],m["minutes"],m["first"],m["last"],m["observed"],m["source_sha"],p["family"],now))
    # Isolated index. Do not include research variants in normal nominations.
    try:
        from backend.grid_stability35 import offer as stability
        stability(directory,tasks[:MAX_BATCH],now)
    except (OSError,sqlite3.Error,ValueError,TypeError,KeyError,ArithmeticError) as exc:
        LOG.warning("Stability study deferred: %s",type(exc).__name__)
    return added

def complete(directory,worker,ident,token,result):
    if not worker.startswith("volunteer-dedicated-") or not isinstance(ident,str) or not re.fullmatch(r"[a-f0-9]{32}",ident) or not isinstance(token,str) or not re.fullmatch(r"[a-f0-9]{64}",token):
        raise Denied(400,"invalid research receipt")
    path=(Path(directory)/queue.FILE).resolve()
    # Independent computation OUTSIDE the SQLite writer transaction.
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=2)) as db:
        row=db.execute("""SELECT payload,token,state,result,expires,lease_until
            FROM jobs WHERE id=? AND owner=? AND kind=? AND worker=? AND state IN ('running','completed')""",
            (ident,public.POOL,KIND,worker)).fetchone()
    if not row or not isinstance(row[1],str) or not hmac.compare_digest(row[1],token):
        raise Denied(409,"research lease invalid")
    if row[2]=="completed":
        if json.loads(row[3])==result:return {"accepted":True}
        raise Denied(409,"research receipt mismatch")
    if time.time()>=min(row[4],row[5]):raise Denied(409,"research lease expired")
    p=json.loads(row[0])
    if not kernel.verify(p,result):
        raise Denied(409,"research candidate replay failed")
    # Every potentially qualified result is fully independently searched;
    # sample the other batches. Most unpromotable results need only replay.
    full=kernel.qualified(result) or int(ident[:4],16)%8==0
    if full and not kernel.verify(p,result,full=True):
        raise Denied(409,"research grid audit failed")
    if not queue.complete(directory,public.POOL,worker,ident,token,result,
        validate=lambda k,payload,answer:k==KIND and payload==p and answer==result):
        raise Denied(409,"research lease changed")
    return {"accepted":True}

def online_dedicated(directory,now):
    p=(Path(directory)/"dedicated-compute.sqlite3").resolve()
    if not p.is_file():return False
    try:
        with closing(sqlite3.connect(p.as_uri()+"?mode=ro",uri=True,timeout=.15)) as db:
            from backend.compute_orchestrator import route
            for raw,slots in db.execute(
                "SELECT capacity,slots FROM nodes WHERE profile='dedicated' AND state='active' AND seen BETWEEN ? AND ? AND slots>0",
                (now-25,now)):
                policy=route("dedicated",json.loads(raw),0,slots)
                if (policy["quant_grid_v1"] and policy["capacity_mib"]>=256
                    and policy["transfer_limit"]>=16000):
                    return True
            return False
    except (OSError,sqlite3.Error,ValueError):return False

def cover(directory,now):
    delay=LOCAL_DELAY*2 if online_dedicated(directory,now) else LOCAL_DELAY
    # Low-frequency fallback only. Orders never depend on research.
    job=queue.claim(directory,public.POOL,LOCAL_WORKER,[KIND],lease=60,min_age=delay,
        admit=lambda k,p:kernel.admissible(p))
    if not job:return False
    p=job["payload"];result=kernel.solve(p)
    return queue.complete(directory,public.POOL,LOCAL_WORKER,job["id"],job["token"],result,
        validate=lambda k,payload,answer:k==KIND and payload==p and answer==result)

def snapshot(directory,now=None):
    now=time.time() if now is None else now
    path=(Path(directory)/queue.FILE).resolve();idx=(Path(directory)/INDEX).resolve()
    empty=dict(protocol=1,queued=0,running=0,completed=0,remote=0,local=0,candidates=0,
        qualified=0,studies=[],research_only=True,as_of=now)
    if not path.is_file() or not idx.is_file():return empty
    with closing(sqlite3.connect(idx.as_uri()+"?mode=ro",uri=True,timeout=.2)) as db:
        db.row_factory=sqlite3.Row
        # One latest dataset per symbol / timeframe / family.
        rows=db.execute("""SELECT * FROM studies s WHERE NOT EXISTS(
          SELECT 1 FROM studies n WHERE n.symbol=s.symbol AND n.minutes=s.minutes AND n.family=s.family
          AND (n.last>s.last OR (n.last=s.last AND n.created>s.created)))
          ORDER BY minutes,symbol,family LIMIT 48""").fetchall()
    if not rows:return empty
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.3)) as db:
        db.row_factory=sqlite3.Row
        ids=[r["id"] for r in rows];marks=",".join("?"*len(ids))
        jobs={r["id"]:r for r in db.execute(f"""SELECT id,state,worker,result,finished,payload
            FROM jobs WHERE owner=? AND kind=? AND id IN ({marks})""",(public.POOL,KIND,*ids))}
    for m in rows:
        job=jobs.get(m["id"])
        if not job:continue
        if job["state"] in ("queued","running"):empty[job["state"]]+=1
        if job["state"]!="completed":continue
        result=json.loads(job["result"]);family=m["family"]
        passed=kernel.qualified(result)
        empty["completed"]+=1;empty["candidates"]+=result["tested"]
        local=job["worker"]==LOCAL_WORKER
        p=json.loads(job["payload"])
        latest_long=kernel.Signals(p["c"]).generate(family,kernel.grid(family)[result["candidate"]])[-1]
        empty["local" if local else "remote"]+=1
        empty["qualified"]+=int(passed)
        empty["studies"].append(dict(symbol=m["symbol"],minutes=m["minutes"],family=family,
            end=m["last"],first=m["first"],source_sha=m["source_sha"],tested=result["tested"],
            job_id=m["id"],dataset_sha256=m["digest"],
            result_sha256=hashlib.sha256(job["result"].encode("utf-8")).hexdigest(),
            latest_long=bool(latest_long),
            params=list(kernel.grid(family)[result["candidate"]]),
            selection_verified=local or passed or int(m["id"][:4],16)%8==0,
            train_bp=result["metrics"][0][1][0],validation_bp=result["metrics"][1][1][0],
            test_base_bp=[r[0][0] for r in result["metrics"][2:]],
            test_stress_bp=[r[1][0] for r in result["metrics"][2:]],
            test_stress_dd_bp=[r[1][1] for r in result["metrics"][2:]],
            hold_stress_bp=[r[2][0] for r in result["metrics"][2:]],
            test_trades=sum(r[1][2] for r in result["metrics"][2:]),
            bootstrap=result["bootstrap"],qualified=passed,worker="ZBook" if local else "auxiliary",
            finished=job["finished"]))
    return empty

class Worker(threading.Thread):
    def __init__(self,directory):
        super().__init__(name="qunbit-quant-grid",daemon=True)
        self.root=Path(directory);self.stopping=threading.Event()
    def close(self):
        self.stopping.set();self.join(timeout=3)
    def run(self):
        from engines.quantum.observer_health import atomic_json
        next_offer=next_cover=next_report=0
        while not self.stopping.is_set():
            now=time.time()
            try:
                if now>=next_offer:
                    next_offer=now+90;offer(self.root,now)
                if now>=next_cover:
                    next_cover=now+10;cover(self.root,now)
                if now>=next_report:
                    next_report=now+15
                    report=snapshot(self.root,now)
                    from backend.quant_context import publish
                    publish(self.root,report,now)
                    from backend import quant_forward
                    try:
                        report["forward"]=quant_forward.refresh(self.root,report,now)
                    except (OSError,sqlite3.Error,ValueError,TypeError,KeyError,IndexError,ArithmeticError) as exc:
                        LOG.warning("Quant forward deferred: %s",type(exc).__name__)
                    try:
                        from backend.grid_stability35 import update
                        report["stability35"]=update(self.root,now)
                    except (OSError,sqlite3.Error,ValueError,TypeError,KeyError,IndexError,ArithmeticError) as exc:
                        LOG.warning("Stability report deferred: %s",type(exc).__name__)
                    atomic_json(self.root/"quant-grid-report.json",report)
            except (OSError,sqlite3.Error,ValueError,TypeError,KeyError,IndexError) as exc:
                LOG.warning("Quant grid deferred: %s",type(exc).__name__)
            self.stopping.wait(POLL)
