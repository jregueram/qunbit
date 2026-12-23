"""Shadow sensitivity study. No model nominations, user data or order interfaces."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from backend import cooperative_compute as public, compute_orchestrator as orch
from engines.inference import compute_queue as queue
from scripts import quant_kernel as kernel

VERSION="grid_stability35.1"
BARS=672
INDEX="grid-stability35.sqlite3"


def index(root):
    db=sqlite3.connect(Path(root)/INDEX,timeout=.3)
    db.row_factory=sqlite3.Row
    db.executescript("""
      CREATE TABLE IF NOT EXISTS windows(id TEXT PRIMARY KEY,parent TEXT UNIQUE,symbol TEXT,minutes INTEGER,
        family TEXT,ending INTEGER,created REAL,completed REAL,report TEXT);
      CREATE INDEX IF NOT EXISTS pending35 ON windows(completed,created);
      CREATE INDEX IF NOT EXISTS latest35 ON windows(symbol,minutes,family,ending);
    """)
    return db


def shorten(p):
    if not kernel.admissible(p) or len(p["o"])<=BARS:return None
    # Keep normalization identical. Only the start of training changes.
    o,c=p["o"][-BARS:],p["c"][-BARS:]
    return dict(version=p["version"],family=p["family"],o=o,c=c,digest=kernel.digest(o,c))


def offer(root,tasks,now):
    prepared=[]
    for parent,p,m in tasks:
        reduced=shorten(p)
        if not reduced:continue
        ident=orch.digest([VERSION,parent,reduced["digest"]])[:32]
        prepared.append((ident,parent,m["symbol"],m["minutes"],p["family"],m["last"],now,reduced))
    if not prepared:return 0
    # Child submission is idempotent. A restart repairs a missing index entry.
    n=0
    with closing(queue.connect(root)) as jobs,jobs:
        jobs.execute("BEGIN IMMEDIATE")
        for ident,*_,payload in prepared:
            if jobs.execute("SELECT 1 FROM jobs WHERE id=?",(ident,)).fetchone():continue
            queue.enqueue(jobs,public.POOL,kernel.KIND,payload,ttl=3600,job_id=ident)
            n+=1
    with closing(index(root)) as db,db:
        db.executemany("INSERT OR IGNORE INTO windows VALUES(?,?,?,?,?,?,?,NULL,NULL)",
                       [r[:-1] for r in prepared])
    return n


def compare(p,a,v,b):
    # Require replay of reported candidates; full rankings are separately
    # checked by quant_research.complete for every potential promotion.
    if (shorten(p)!=v or not kernel.verify(p,a) or not kernel.verify(v,b)):
        raise ValueError("unverified pair")
    family=p["family"]
    trials=kernel.grid(family)
    si=kernel.Signals(v["c"])
    result=[]
    for candidate in (a["candidate"],b["candidate"]):
        flags=si.generate(family,trials[candidate])
        margins=[]
        for i,window in enumerate(kernel.windows(BARS)[2:],2):
            stress=kernel.sim(v["o"],flags,*window,kernel.COSTS[1])[0]
            hold=b["metrics"][i][2][0]
            margins.append(stress-max(0,hold))
        result.append(dict(candidate=candidate,long=flags[-1],minimum_excess_bp=min(margins)))
    same=result[0]["long"]==result[1]["long"]
    return dict(version=VERSION,original=result[0],shifted=result[1],same_signal=same,
        same_params=a["candidate"]==b["candidate"],authority=False,
        stable=same and min(x["minimum_excess_bp"] for x in result)>0)


def used(root,ids):
    path=(Path(root)/"dedicated-compute.sqlite3").resolve()
    if not path.is_file():return {}
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.2)) as db:
        return dict(db.execute("""SELECT r.job,r.sha FROM receipts r JOIN used u
            ON u.job=r.job AND r.node=u.node AND r.sha=u.receipt_sha
            WHERE u.consumer='grid_stress' AND r.validation='verified' AND r.job IN ("""
            +",".join("?" for _ in ids)+")",tuple(ids)))


def update(root,now):
    from backend.quant_research import LOCAL_WORKER
    with closing(index(root)) as db:
        rows=db.execute("""SELECT * FROM windows WHERE completed IS NULL AND created BETWEEN ? AND ?
                           ORDER BY created,id LIMIT 96""",(now-7200,now)).fetchall()
        ids={key for row in rows for key in (row["parent"],row["id"])}
        changes=[]
        if rows:
            with closing(queue.connect(root)) as q:
                jobs={r["id"]:r for r in q.execute("""SELECT * FROM jobs WHERE owner=? AND kind=?
                    AND state='completed' AND finished<=? AND id IN ("""
                    +",".join("?" for _ in ids)+")",(public.POOL,kernel.KIND,now,*ids))}
            remote=used(root,[key for key,j in jobs.items() if j["worker"]!=LOCAL_WORKER]) if jobs else {}
            for row in rows:
                pair=[jobs.get(row[k]) for k in ("parent","id")]
                if not all(pair):continue
                if any(j["worker"]!=LOCAL_WORKER and remote.get(j["id"])!=orch.proof(j) for j in pair):continue
                try:
                    x=compare(*(json.loads(j[k]) for j in pair for k in ("payload","result")))
                except (IndexError,KeyError,ValueError,TypeError,ArithmeticError):
                    continue
                x.update(remote=[j["worker"]!=LOCAL_WORKER for j in pair],
                         receipt_sha=[orch.proof(j) for j in pair])
                changes.append((now,orch.encode(x),row["id"]))
                # Bound each pass independently of the trade and ingestion loops.
                if len(changes)>=12:break
            with db:
                db.executemany("UPDATE windows SET completed=?,report=? WHERE id=? AND completed IS NULL",changes)
        latest=db.execute("""SELECT report FROM windows w WHERE NOT EXISTS(
            SELECT 1 FROM windows n WHERE n.symbol=w.symbol AND n.minutes=w.minutes AND n.family=w.family
            AND (n.ending,n.created,n.id)>(w.ending,w.created,w.id))""").fetchall()
        checked=[json.loads(row[0]) for row in latest if row[0]]
        return dict(version=VERSION,authority=False,window=BARS,latest=len(latest),checked=len(checked),
            remote_short=sum(x["remote"][1] for x in checked),stable=sum(x["stable"] for x in checked),
            same_signal=sum(x["same_signal"] for x in checked),same_params=sum(x["same_params"] for x in checked))
