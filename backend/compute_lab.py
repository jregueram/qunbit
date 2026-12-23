"""Shadow-only consumers of validated auxiliary work. The paper engine does not wait for this worker."""
from contextlib import closing
import json
import logging
import math
from pathlib import Path
import sqlite3
import threading
import time
from backend import compute_orchestrator as o, cluster_compute as cc
from backend import cooperative_compute as public, research_pool as research
from scripts import risk_kernel as lab, quant_kernel as grid
from engines.inference import compute_queue as queue

LOG=logging.getLogger(__name__)
PANEL="compute-intelligence.json"


def anonymous(root,batch,p,scope,now):
    if not lab.admissible(p) or len(o.encode(p))>14800:return
    ident=o.digest([lab.KIND,batch])[:32]
    with cc.registry(root) as db:
        db.execute("INSERT OR IGNORE INTO derived VALUES(?,?,?,?)",(ident,batch,scope,now))
    queue.submit(root,public.POOL,lab.KIND,p,ttl=900,job_id=ident)
    return ident


def transform(k,p,a):
    if k==public.history.KIND:
        v=p["returns_bp"]
        # One bar of latency before each analogue, then three 5-minute bars.
        returns=[round((math.prod(1+x/10000 for x in v[i+7:i+10])-1)*10000,3) for i in a["starts"]]
        if not returns:return None
        m,s=a["moments"][1]
        return dict(historical_mean_bp=round(sum(returns)/len(returns),4),
                    vol_bp=round(math.sqrt(max(0,12*s-m*m))/12,3),samples=len(returns))
    if k==public.KIND:
        return dict(mean_bp=a["sum_bp"]/a["count"],span_bp=a["maximum_bp"]-a["minimum_bp"],
                    positive_fraction=a["positive"]/a["count"])
    if k==research.NEWS:
        return dict(overlap=a["similar_pairs"]/max(1,a["articles"]*(a["articles"]-1)/2),
                    topic_fraction=[x/a["articles"] for x in a["topics"]])
    if k==grid.KIND:
        return dict(qualified=grid.qualified(a),tried=a["tested"],family=p["family"],
                    stress_floor_bp=min(t[1][0] for t in a["metrics"][2:]))
    if k==lab.KIND:
        if p["task"]=="regime":
            return dict(a,gain_ae_bp=a["zero_ae_bp"]-a["test_ae_bp"])
        return dict(a,delta_micro=[z[0]-a["arms"][0][0] for z in a["arms"]])


def consume(root,now,limit=80):
    # Read each immutable queue record against its bound receipt before consumption.
    with cc.registry(root) as db:
        rows=db.execute("""SELECT r.* FROM pending_use p JOIN receipts r ON r.job=p.job
           WHERE p.finished<=? ORDER BY p.finished,p.job LIMIT ?""",(now,limit)).fetchall()
    if not rows:return 0
    with closing(queue.connect(root)) as db:
        h=','.join('?'*len(rows))
        jobs={r["id"]:r for r in db.execute(f"""SELECT * FROM jobs WHERE owner=? AND state='completed'
             AND id IN ({h})""",(public.POOL,*(r["job"] for r in rows)))}
    uses=[]
    for row in rows:
        k=row["kind"];job=jobs.get(row["job"])
        if not job or row["sha"]!=o.proof(job) or row["result"]!=job["result"]:continue
        p=json.loads(job["payload"]);a=json.loads(row["result"])
        feature=transform(k,p,a)
        if not feature:continue
        consumer=o.PROFILES[k][-1]
        if k==lab.KIND:consumer=p["task"]
        if k==public.history.KIND and len(p["returns_bp"])>=96 and 0<=now-p.get("end",0)<600:
            instrument=p.get("instrument","")
            if instrument.endswith(("USD","USDT")):
                batch=job["id"]
                ident=anonymous(root,batch,dict(task="regime",rows=p["returns_bp"]),
                        "USDT" if instrument.endswith("USDT") else "USD",now)
                if ident:feature["derived"]=ident
        # now is only the input cutoff. Validation, transformation and any
        # derived enqueue may finish much later than the beginning of this pass.
        consumed_at=time.time()
        if consumed_at>=job["finished"]:
            uses.append((row["job"],row["node"],consumer,o.encode(feature),consumed_at,row["sha"]))
    with cc.registry(root) as db:
        db.executemany("INSERT OR IGNORE INTO used VALUES(?,?,?,?,?,?)",uses)
    return len(uses)


def offer_pairs(root,now,*,since=None):
    from learning.paired15 import chunks
    for batch,values in chunks(root,now,since=since):
        key=batch.split("-")
        if len(key)!=4 or key[1] not in ("USD","USDT") or key[0] not in ("p15","p15b"):continue
        if not values or len(values[0])!=(6 if key[0]=="p15" else 5):continue
        with closing(queue.connect(root)) as q:
            if q.execute("SELECT 1 FROM jobs WHERE id=? AND owner=?",(o.digest([lab.KIND,batch])[:32],public.POOL)).fetchone():
                continue
        anonymous(root,batch,dict(task="paired",rows=values),key[1],now)


def fallback(root,now):
    # Age only queued work. The queue's own lease recovery is authoritative.
    deadline=time.monotonic()+2
    with cc.registry(root) as db:
        active=db.execute("""SELECT 1 FROM nodes WHERE profile='dedicated'
            AND state='active' AND slots>0 AND seen BETWEEN ? AND ? LIMIT 1""",(now-25,now)).fetchone()
    for _ in range(4 if active else 10):
        if time.monotonic()>=deadline:break
        job=queue.claim(root,public.POOL,"hp-risk-lab",[lab.KIND],lease=15,min_age=45 if active else 12,
            admit=lambda k,p:lab.admissible(p))
        if not job:break
        answer=lab.solve(job["payload"])
        if queue.complete(root,public.POOL,"hp-risk-lab",job["id"],job["token"],answer,validate=lab.valid):
            value=transform(lab.KIND,job["payload"],answer)
            with cc.registry(root) as db:
                db.execute("INSERT OR IGNORE INTO used VALUES(?,?,?,?,?,?)",(job["id"],"local",
                    job["payload"]["task"],o.encode(value),time.time(),o.digest([job["id"],answer])))


def summary(root):
    # Incremental diagnostic features, never a source of order authority.
    with cc.registry(root) as db:
        rows=db.execute("""SELECT consumer,feature,d.scope,u.node FROM used u LEFT JOIN derived d ON d.job=u.job
          ORDER BY u.rowid DESC LIMIT 4096""").fetchall()
    groups={};pairs={}
    for name,raw,scope,node in rows:
        a=json.loads(raw)
        g=groups.setdefault(name,dict(samples=0,remote=0))
        g["samples"]+=1
        g["remote"]+=int(node!="local")
        for key in ("historical_mean_bp","vol_bp","positive_fraction","overlap","stress_floor_bp","gain_ae_bp","test"):
            if key in a:g[key]=g.get(key,0)+a[key]
        if name=="paired":
            label=scope+"-"+str(len(a["arms"]))
            table=pairs.setdefault(label,dict(n=0,deltas=[0]*len(a["arms"])))
            table["n"]+=a["n"]
            for i,x in enumerate(a["delta_micro"]):table["deltas"][i]+=x
    for g in groups.values():
        for key in list(g):
            if key not in ("samples","remote","test","gain_ae_bp"):g[key]=round(g[key]/g["samples"],5)
    return dict(features=groups,paired_micro=pairs,window=4096)


def read_panel(root,now):
    try:
        p=Path(root)/PANEL
        if p.stat().st_size>524288:return {}
        item=json.loads(p.read_bytes())
        if 0<=now-item["at"]<150:return item
    except (OSError,ValueError,KeyError,TypeError):pass
    return {}


def specialist_expiry(root,now):
    from agents.review_bus import recover
    recover(root,now)


def physical_shadow(root,now):
    from learning.physical_histograms import schedule
    schedule(root)


def reserve31(root,now):
    from learning.reserve_watch31 import tick
    tick(root,now)


def panel(root,now):
    import importlib
    from engines.quantum.observer_health import atomic_json
    report=dict(at=now,version=o.VERSION,authority=False,**summary(root))
    for k,module,method in [("mobile21","backend.mobile_history21","panel"),
                            ("selection21","learning.watcher21","panel"),
                            ("limit22","learning.limit_watch22","panel"),
                            ("feed23","learning.research_socket23","panel"),
                            ("share24","learning.share24","panel"),
                            ("confirm33","learning.confirm33","panel"),
                            ("reserve31","learning.reserve_watch31","panel"),
                            ("flow24","learning.watch_flow24","panel"),
                            ("osc24","learning.osc_watch24","panel"),
                            ("tape24","learning.tape_watch24","panel"),
                            ("experiment19","learning.observer19","panel"),("pairs","learning.paired15","report"),("study","learning.netprob_study","report"),
                            ("router","agents.model_router_v2","status"),("system","backend.compute_metrics","panel")]:
        try:
            report[k]=getattr(importlib.import_module(module),method)(root)
        except (ImportError,AttributeError,ValueError,TypeError,KeyError,sqlite3.Error,OSError) as exc:
            report[k]={"unavailable":type(exc).__name__}
    atomic_json(Path(root)/PANEL,report)


class Worker(threading.Thread):
    def __init__(self,root):
        super().__init__(daemon=True,name="qunbit-compute-lab")
        self.root=Path(root)
        self.stop_event=threading.Event()
        self.pair_end=None

    def new_pairs(self,root,now):
        from learning.paired15 import complete_through
        end=complete_through(now)
        if self.pair_end is not None and end<=self.pair_end:return
        offer_pairs(root,now,since=self.pair_end)
        self.pair_end=end

    def close(self):
        self.stop_event.set()
        self.join(3)

    def run(self):
        from backend import mobile_history21
        deadlines={}
        while not self.stop_event.is_set():
            for seconds,fn in ((3,o.validate_backlog),(1,consume),(3,mobile_history21.consume),(8,fallback),(8,specialist_expiry),(30,self.new_pairs),(10,reserve31),(120,physical_shadow),(30,panel)):
                now=time.time()
                if now<deadlines.get(fn,0):continue
                deadlines[fn]=now+seconds
                try:
                    if fn==o.validate_backlog:fn(self.root)
                    else:fn(self.root,now)
                except Exception as exc:
                    LOG.warning("Shadow task %s deferred: %s",fn.__name__,type(exc).__name__)
                if self.stop_event.is_set():break
            self.stop_event.wait(1)

