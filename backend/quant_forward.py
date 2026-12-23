"""Frozen, independent future-only shadow studies. No access to the order path."""
from contextlib import closing
from pathlib import Path
import json, sqlite3, time
from scripts import quant_kernel as kernel
from backend import quant_research as q
from backend import cooperative_compute as public
from engines.inference import compute_queue as queue

FILE="quant-forward.sqlite3"
RATE=.014
SIZE=20.
MIN_FEE=.05

def connect(root):
    db=sqlite3.connect(Path(root)/FILE,timeout=1)
    db.row_factory=sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS cohorts(
      symbol TEXT,minutes INTEGER,job TEXT UNIQUE,family TEXT,params TEXT,
      dataset_sha TEXT,frozen REAL,body TEXT,PRIMARY KEY(symbol,minutes))""")
    db.execute("""CREATE TABLE IF NOT EXISTS observations(
      job TEXT,ended INTEGER,observed REAL,body TEXT,PRIMARY KEY(job,ended))""")
    db.commit()
    return db

def initial(s,now):
    return dict(state="exploratory",last_end=s["end"],known=now,pending=s["latest_long"],
                cash=100.,position=0.,closed_trades=0,bars=0,fees=0.,peak=100.,drawdown=0.,
                liquidation=100.,historical_qualified=bool(s["qualified"]),order_authority=False)

def step(old,o,c,meta,family,params,now):
    """One new closed bar. Prior signal must predate the hypothetical execution close."""
    s=dict(old)
    end=meta["last"];period=meta["minutes"]*60
    if s["state"]!="exploratory" or end<=s["last_end"]:return s
    if not (end==s["last_end"]+period and s["known"]<end<=meta["observed"]<=now):
        s.update(state="suspended_gap",gap_end=end)
        return s
    s["position"]*=c[-1]/c[-2]
    fee=0.
    if s["pending"] and s["position"]==0 and s["cash"]>=SIZE+max(MIN_FEE,SIZE*RATE):
        fee=max(MIN_FEE,SIZE*RATE);s["cash"]-=SIZE+fee;s["position"]=SIZE
    elif not s["pending"] and s["position"]>0:
        fee=max(MIN_FEE,s["position"]*RATE)
        s["cash"]+=s["position"]-fee;s["position"]=0.;s["closed_trades"]+=1
    s["fees"]+=fee
    nav=s["cash"]+max(0.,s["position"]-max(MIN_FEE,s["position"]*RATE)) if s["position"] else s["cash"]
    s["peak"]=max(s["peak"],nav);s["drawdown"]=min(s["drawdown"],nav/s["peak"]-1.)
    s.update(last_end=end,known=now,pending=bool(kernel.Signals(c).generate(family,params)[-1]),
             bars=s["bars"]+1,liquidation=nav)
    return s

def refresh(root,report,now):
    groups={}
    for s in report.get("studies",[]):
        groups.setdefault((s["symbol"],s["minutes"]),[]).append(s)
    path=(Path(root)/queue.FILE).resolve()
    with closing(connect(root)) as db,db:
        for (symbol,minutes),rows in groups.items():
            if db.execute("SELECT 1 FROM cohorts WHERE symbol=? AND minutes=?",(symbol,minutes)).fetchone():continue
            # The nomination ignores all held-out results and waits for every family.
            if set(x["family"] for x in rows)!=set(kernel.FAMILIES):continue
            picks=[x for x in rows if x["train_bp"]>0 and x["validation_bp"]>0 and x["finished"]<=now]
            if not picks:continue
            s=max(picks,key=lambda x:(min(x["train_bp"],x["validation_bp"]),x["train_bp"]+x["validation_bp"],x["job_id"]))
            with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.2)) as jobs:
                row=jobs.execute("SELECT payload,result,finished FROM jobs WHERE id=? AND kind=? AND owner=? AND state='completed'",
                                 (s["job_id"],kernel.KIND,public.POOL)).fetchone()
            if not row or row[2]>now:continue
            p,r=json.loads(row[0]),json.loads(row[1])
            if p["digest"]!=s["dataset_sha256"] or not kernel.verify(p,r,full=True):continue
            ds=q.dataset(root,symbol,minutes,now)
            if not ds or ds[2]["digest"]!=p["digest"] or ds[2]["last"]!=s["end"]:continue
            db.execute("INSERT OR IGNORE INTO cohorts VALUES(?,?,?,?,?,?,?,?)",
                (symbol,minutes,s["job_id"],s["family"],json.dumps(s["params"]),p["digest"],now,json.dumps(initial(s,now))))
        rows=db.execute("SELECT * FROM cohorts").fetchall()
        for r in rows:
            old=json.loads(r["body"])
            if old["state"]!="exploratory":continue
            ds=q.dataset(root,r["symbol"],r["minutes"],now)
            if not ds:continue
            o,c,m=ds
            if not kernel.admissible(dict(version=kernel.VERSION,family=r["family"],digest=m["digest"],o=o,c=c)):continue
            new=step(old,o,c,m,r["family"],json.loads(r["params"]),now)
            if new==old:continue
            db.execute("INSERT OR IGNORE INTO observations VALUES(?,?,?,?)",(r["job"],m["last"],now,json.dumps(new)))
            db.execute("UPDATE cohorts SET body=? WHERE job=?",(json.dumps(new),r["job"]))
        out=[]
        for r in db.execute("SELECT * FROM cohorts ORDER BY minutes,symbol"):
            s=json.loads(r["body"])
            out.append(dict(symbol=r["symbol"],minutes=r["minutes"],job_id=r["job"],family=r["family"],
                       params=json.loads(r["params"]),frozen=r["frozen"],bars=s["bars"],
                       closed_trades=s["closed_trades"],liquidation_usd=round(s["liquidation"],4),
                       fees_usd=round(s["fees"],4),drawdown_pct=round(s["drawdown"]*100,4),
                       status=s["state"],historical_qualified=s["historical_qualified"],order_authority=False))
        return out
