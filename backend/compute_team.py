"""Administrator-only observed public compute throughput, not theoretical FLOPS."""
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from backend import cooperative_compute as public
from backend.mobile_capacity import get as capacity
from backend.pool_resources import DIRECTION
from backend.research_pool import NEWS
from backend import cluster_compute as cluster
from scripts import risk_kernel, quant_kernel

KINDS=(public.KIND,DIRECTION,public.history.KIND,NEWS,risk_kernel.KIND,quant_kernel.KIND)
LABELS=("summaries","forecasts","histories","news","risk","grid")

WINDOW=300
CONTACT=90

def _read(path):
    return sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=0.5)

def _tables(db):
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

def _counts():
    return dict(numerical=0,forecasts=0,returns=0,tasks=0)

def _cluster(directory, now, known, aliases):
    path=directory/cluster.DB
    if not path.is_file():return
    with closing(_read(path)) as db:
        db.execute("BEGIN")
        tables=_tables(db)
        for node,label,seen,state,cap,slots in db.execute(
                "SELECT id,label,seen,state,capacity,slots FROM nodes WHERE state!='revoked'"):
            key="node-"+node
            for i in range(cluster.MAX_SLOTS):
                aliases[cluster.worker_id(node,i)]=key
            capacity=json.loads(cap or "{}")
            item=known[key]=dict(name=label,family="cluster",last_contact=seen,capacity={},
                cores=capacity.get("threads"),review_count=0,review_ms=0,
                slots=slots if state=="active" and 0<=now-seen<=25 else 0,paused=state!="active")
            if {"receipts","used"} <= tables:
                # Count consumption within the same accepted cohort. Each task counts once.
                v,u,early=db.execute("""SELECT count(*),count(u.job),count(CASE WHEN u.at<r.finished THEN 1 END) FROM receipts r LEFT JOIN used u
                    ON u.node=r.node AND u.job=r.job AND u.receipt_sha=r.sha AND u.at<=?
                    WHERE r.node=? AND r.finished BETWEEN ? AND ? AND r.validation='verified'""",
                    (now,node,now-WINDOW,now)).fetchone()
                item.update(verified_5m=v,consumed_5m=u,clock_anomalies_5m=early)


def _specialists(directory,now):
    from agents import review_bus as bus
    path=directory/bus.DB
    if not path.is_file():return []
    with closing(_read(path)) as db:
        return [dict(executor=x,batches=b,viewed=v,advisory=a) for x,b,v,a in db.execute(
            """SELECT executor,count(*),
             sum(EXISTS(SELECT 1 FROM consumers WHERE job=id AND consumer='registry' AND first_at<=?)),
             sum(EXISTS(SELECT 1 FROM consumers WHERE job=id AND consumer='role_receipts' AND first_at<=?))
             FROM batches WHERE verified BETWEEN ? AND ? GROUP BY executor""",(now,now,now-WINDOW,now))]


def snapshot(directory, owner, peer_report, now):
    directory=Path(directory)
    known={}
    sources=dict(queue=True,volunteers=True,cluster=True,specialists=True)
    aliases={"hp-quant-research":"hp","hp-risk-lab":"hp"}
    try:
        _cluster(directory,now,known,aliases)
    except (OSError,sqlite3.Error,ValueError,TypeError,AttributeError):
        sources["cluster"]=False
    specialists=[]
    try:
        specialists=_specialists(directory,now)
    except (OSError,sqlite3.Error,ValueError):
        sources["specialists"]=False
    for row in peer_report.get("devices",[]):
        device=row["device"]
        key="hp" if device=="server" else public.android_id(owner,device)
        known[key]=dict(name=row["name"],family="hp" if key=="hp" else "android",
                        last_contact=row.get("last_seen"),capacity=row.get("capacity") or {},
                        cores=os.cpu_count() if key=="hp" else None,
                        review_ms=max(0,row.get("ms") or 0),
                        review_count=max(0,(row.get("paper") or {}).get("window_count") or 0))
    path=directory/"volunteer-installations.sqlite3"
    if path.is_file():
        try:
            with closing(_read(path)) as db:
                tables=_tables(db)
                if "devices" in tables:
                    contacts=dict(db.execute("SELECT worker,seen FROM volunteer_contacts")) if "volunteer_contacts" in tables else {}
                    for dev,family,cores in db.execute("SELECT device,family,cores FROM devices ORDER BY device"):
                        key="volunteer-"+dev
                        c=capacity(db,key,now)
                        seen=contacts.get(key,c.get("last_seen"))
                        known[key]=dict(name=family.capitalize()+" · "+dev[-6:],family=family,
                            last_contact=seen,capacity=c,cores=cores,review_ms=0,review_count=0)
        except (OSError,sqlite3.Error,ValueError,TypeError):
            sources["volunteers"]=False
    kinds=dict.fromkeys(LABELS,0)
    totals={5:_counts(),24:_counts()}
    historical={5:_counts(),24:_counts()}
    for row in known.values():
        row.update(window_5m=_counts(),window_24h=_counts(),last_receipt=None,active_tasks=0,kinds_5m=dict(kinds))
    unknown_workers=set()
    active_unknown=0
    q=directory/public.queue.FILE
    sources["queue"]=q.is_file()
    if q.is_file():
        try:
            with closing(_read(q)) as db:
                if "jobs" not in _tables(db):
                    sources["queue"]=False
                else:
                    db.execute("BEGIN")
                    records=db.execute("""SELECT worker,kind,count(*),
                      sum(CASE WHEN finished>=? THEN 1 ELSE 0 END),
                      sum(CASE WHEN kind=? AND json_valid(result) THEN coalesce(json_extract(result,'$.count'),0) ELSE 0 END),
                      sum(CASE WHEN finished>=? AND kind=? AND json_valid(result) THEN coalesce(json_extract(result,'$.count'),0) ELSE 0 END),
                      max(finished)
                      FROM jobs WHERE owner=? AND kind IN (?,?,?,?,?,?) AND state='completed'
                      AND finished BETWEEN ? AND ? GROUP BY worker,kind""",
                      (now-WINDOW,public.KIND,now-WINDOW,public.KIND,public.POOL,*KINDS,now-86400,now)).fetchall()
                    active=db.execute("""SELECT worker,count(*) FROM jobs WHERE owner=? AND kind IN (?,?,?,?,?,?)
                      AND state='running' AND created<=? AND expires>? AND lease_until>?
                      GROUP BY worker""",(public.POOL,*KINDS,now,now,now)).fetchall()
                    for worker,kind,n24,n5,r24,r5,last in records:
                        name="forecasts" if kind==DIRECTION else "numerical"
                        n5,n24,r5,r24=int(n5 or 0),int(n24 or 0),int(r5 or 0),int(r24 or 0)
                        worker=aliases.get(worker,worker)
                        row=known.get(worker)
                        label=LABELS[KINDS.index(kind)]
                        kinds[label]+=n5
                        if row is not None:
                            row["kinds_5m"][label]+=n5
                            row["last_receipt"]=max(row["last_receipt"] or 0,last)
                        elif n5:
                            unknown_workers.add(worker)
                        for window,n,returns in ((5,n5,r5),(24,n24,r24)):
                            dest=row["window_5m" if window==5 else "window_24h"] if row is not None else historical[window]
                            for target in (dest,totals[window]):
                                target[name]+=n
                                target["tasks"]+=n
                                target["returns"]+=returns
                    for worker,n in active:
                        worker=aliases.get(worker,worker)
                        if worker in known:known[worker]["active_tasks"]+=n
                        else:active_unknown+=n
        except (OSError,sqlite3.Error,ValueError,TypeError):
            sources["queue"]=False
    rows=[]
    for row in known.values():
        seen=row["last_contact"]
        row["recent_contact"]=bool(type(seen) in (int,float) and 0<=now-seen<=CONTACT)
        row["share_pct"]=round(100*row["window_5m"]["tasks"]/totals[5]["tasks"],2) if totals[5]["tasks"] else None
        row["contributed"]=bool(row["window_5m"]["tasks"] or row["review_count"] or row["review_ms"])
        # Explicit allowlist: never send installation credentials or raw capacity blobs.
        cap=row.pop("capacity")
        telemetry=cap.get("telemetry") or {}
        sample=telemetry.get("sample_at")
        ms=telemetry.get("sample_elapsed_ms")
        tokens=telemetry.get("sample_input_tokens")
        row["model_available"]=bool(cap.get("fresh") and cap.get("input_token_budget",0)>0)
        row["model_context"]=cap.get("context_tokens") if row["model_available"] else None
        row["reported_tokens_per_s"]=round(1000*tokens/ms,2) if (
            row["model_available"] and type(sample) in (int,float) and 0<=now-sample<=1800
            and type(ms) is int and ms>0 and type(tokens) is int and tokens>0) else None
        rows.append(row)
    rows.sort(key=lambda r:(r["family"]!="hp",not r["contributed"],not r["recent_contact"],r["name"]))
    return dict(as_of=now,window_s=WINDOW,contact_window_s=CONTACT,
                kinds_5m=kinds,specialists_5m=specialists,
                tasks_per_min=round(totals[5]["tasks"]/(WINDOW/60),2),
                registered_devices=len(rows),recent_devices=sum(r["recent_contact"] for r in rows),
                contributing_devices=sum(r["contributed"] for r in rows),
                public_contributing_devices=sum(r["window_5m"]["tasks"]>0 for r in rows),
                unattributed_workers_5m=len(unknown_workers),
                active_tasks=sum(r["active_tasks"] for r in rows)+active_unknown,
                totals_5m=totals[5],totals_24h=totals[24],
                unattributed_5m=historical[5],unattributed_24h=historical[24],
                measured_review_s=round(max(0,peer_report.get("measured_ms") or 0)/1000,3),
                numerical_per_min=round(totals[5]["numerical"]/(WINDOW/60),2),
                returns_per_min=round(totals[5]["returns"]/(WINDOW/60),2),
                forecasts_per_min=round(totals[5]["forecasts"]/(WINDOW/60),2),
                sources=sources,devices=rows[:128],omitted_devices=max(0,len(rows)-128))
