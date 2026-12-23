"""Owner-only, repeatable metrics. No PnL extrapolation or pooled currencies."""
import datetime as dt
import json
import math
from contextlib import closing
from pathlib import Path
import sqlite3
import time


def read(root,name):
    return sqlite3.connect((Path(root)/(name+'.sqlite3')).resolve().as_uri()+'?mode=ro',uri=True,timeout=.5)


def latency(samples):
    x=sorted(samples)
    return {str(p):round(x[math.ceil(p*len(x)/100)-1],2) if x else None for p in (50,95)}


def collect(root,now=None):
    from backend.station import paper
    from backend.cooperative_compute import POOL
    now=now or time.time()
    data=dict(at=now,utc=dt.datetime.fromtimestamp(now,dt.timezone.utc).isoformat())
    v=paper(root,0,now)
    data["ledger"]={k:v[k] for k in ("mode","ledger","halted","last_cycle","equity_usd")}
    with closing(read(root,"dedicated-compute")) as db:
        data["nodes"]=[dict(profile=p,accepted=n,age_s=round(now-t,1),metrics=json.loads(s)) for p,n,t,s in
                       db.execute("SELECT profile,accepted,seen,capacity FROM nodes WHERE state='active'")]
    with closing(read(root,"compute-queue")) as db:
        counts={};timings=[];recent=0
        for k,t,s in db.execute("""SELECT kind,finished,created FROM jobs WHERE owner=? AND state='completed'
          AND worker LIKE 'volunteer-dedicated-%' AND finished<=?""",(POOL,now)):
            counts[k]=counts.get(k,0)+1
            if t>=now-3600:
                timings.append(1000*(t-s));recent+=1
        data.update(remote_by_kind=counts,remote_completed=sum(counts.values()),remote_last_hour=recent,
                    queued_to_complete_ms_last_hour=latency(timings))
    with closing(read(root,"agent-advisory")) as db:
        s=db.execute("""SELECT role,started,finished FROM role_receipts
          WHERE state='completed' AND finished BETWEEN ? AND ?""",(now-86400,now)).fetchall()
        data["roles_24h"]=dict(active=len({x[0] for x in s}),inferences=len(s),elapsed_ms=latency([1000*(b-a) for _,a,b in s if a and b>=a]))
    with closing(read(root,"native-horizons-v95")) as db:
        rows=db.execute("""SELECT horizon,count(*),count(realized),avg(abs(realized-predicted)),
          avg((realized-predicted)*(realized-predicted)),
          avg(CASE WHEN realized<>0 THEN CASE WHEN realized*predicted>0 THEN 1.0 ELSE 0 END END)
          FROM forecasts WHERE frozen<=? AND (observed IS NULL OR observed<=?) GROUP BY horizon""",(now,now))
        data["horizons"]={str(h//60):dict(n=n,mature=m,mae_pp=100*err if m else None,
          rmse_pp=100*math.sqrt(sq) if m else None,direction_nonflat=acc) for h,n,m,err,sq,acc in rows}
    with closing(read(root,"hybrid-learning-v93")) as db:
        data["legacy_paired"]={c:dict(n=n,priced=p) for c,n,p in db.execute("""SELECT currency,count(*),
          count(proceeds) FROM timed_probes WHERE currency IN ('USD','USDT') AND horizon=15 AND entered<=?
          GROUP BY currency""",(now,))}
    return data


if __name__=="__main__":
    import argparse
    p=argparse.ArgumentParser()
    p.add_argument("output",type=Path)
    p.add_argument("--root",default=Path("data/qunbit-v02"),type=Path)
    a=p.parse_args()
    d=collect(a.root)
    with a.output.open("x",encoding="utf-8") as f:json.dump(d,f,indent=2)
    print(d)

