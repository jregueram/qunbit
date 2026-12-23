"""Window-aligned operational evidence, no private inputs or remote credentials."""
from collections import Counter
from contextlib import closing
import datetime as dt
import json
from pathlib import Path
import sqlite3
import time
from backend.compute_orchestrator import proof
from scripts.compute_campaign import evaluate
from scripts.compute_baseline import read,latency
from backend.cooperative_compute import POOL
from agents.model_router_v2 import status as routing


def period(root,start,end):
    if not start<end:raise ValueError("empty interval")
    window=end-start
    def summarize(rows):
        return dict(n=len(rows),hourly=round(len(rows)*3600/window,2),kinds=dict(Counter(a[0] for a in rows)),
          queue_ms=latency([1000*(a[2]-a[1]) for a in rows]))
    with closing(read(root,"compute-queue")) as q:
        rows=q.execute("""SELECT kind,created,finished,worker FROM jobs WHERE owner=? AND state='completed'
            AND finished>=? AND finished<?""",(POOL,start,end)).fetchall()
    remote=[a for a in rows if (a[3] or "").startswith("volunteer-dedicated-")]
    by_history=[a for a in rows if a[0]=="public_history_5m_v1"]
    hist_r=[a for a in remote if a[0]=="public_history_5m_v1"]
    router=routing(root,now=end,since=start)
    return dict(start=start,end=end,seconds=window,remote=summarize(remote),history=summarize(hist_r),
        history_total=len(by_history),remote_history_pct=round(100*len(hist_r)/len(by_history),3) if by_history else None,
        router={k:router.get(k) for k in ("valid_inferences","latency_median_s","latency_p95_s","unavailable",
            "tokens_s","routed","late","attempts","models")})


def check_sample(root,cutoff):
    with closing(read(root,"dedicated-compute")) as d:
        d.row_factory=sqlite3.Row
        rows=d.execute("""SELECT r.*,u.consumer,u.receipt_sha,u.at AS used_at FROM receipts r
            JOIN used u ON u.job=r.job AND u.node=r.node WHERE r.started IS NOT NULL AND r.finished<=?
            AND u.at<=? ORDER BY r.finished DESC LIMIT 128""",(cutoff,cutoff)).fetchall()
    proofs={}
    with closing(read(root,"compute-queue")) as q:
        q.row_factory=sqlite3.Row
        for x in rows:
            j=q.execute("SELECT * FROM jobs WHERE id=? AND owner=? AND state='completed'",(x["job"],POOL)).fetchone()
            if (not j or not x["receipt_sha"]==x["sha"]==proof(j) or x["worker"]!=j["worker"]
                or x["used_at"]<x["finished"] or x["result"]!=j["result"]):
                raise ValueError("unbound research contribution")
            if x["consumer"] not in proofs:
                proofs[x["consumer"]]={k:x[k] for k in ("job","kind","assigned","started","ended","finished","used_at","sha")}
    return dict(verified=len(rows),examples=proofs)


def paired_proofs(root,cutoff):
    """Bind complete 15m windows to their remote computation and final research use."""
    from backend import compute_lab
    from backend.compute_orchestrator import digest,encode,verify
    from learning.paired15 import chunks
    from scripts import risk_kernel
    counts=Counter()
    groups={}
    examples={}
    with closing(read(root,"dedicated-compute")) as d,closing(read(root,"compute-queue")) as q:
        d.row_factory=q.row_factory=sqlite3.Row
        for batch,values in chunks(root,cutoff):
            ident=digest([risk_kernel.KIND,batch])[:32]
            currency=batch.split("-")[1]
            label=f"{currency}-{len(values[0])}"
            counts["eligible"]+=1
            row=d.execute("""SELECT u.node,u.at,u.receipt_sha,u.feature,r.sha,r.finished,r.worker,r.result,
                r.input_sha,r.validation,r.assigned,r.started,r.ended,d.scope,d.parent
                FROM used u JOIN derived d ON d.job=u.job
                LEFT JOIN receipts r ON r.job=u.job AND r.node=u.node
                WHERE u.job=? AND u.consumer='paired' AND u.at<=?""",(ident,cutoff)).fetchone()
            if not row:
                counts["without_use"]+=1
                continue
            j=q.execute("SELECT * FROM jobs WHERE id=? AND owner=? AND state='completed'",(ident,POOL)).fetchone()
            payload={"task":"paired","rows":values}
            if (not j or j["finished"]>cutoff or j["kind"]!=risk_kernel.KIND or
                row["scope"]!=currency or row["parent"]!=batch or
                encode(json.loads(j["payload"]))!=encode(payload) or not verify(j)):
                raise ValueError("invalid paired computation")
            result=json.loads(j["result"])
            feature=compute_lab.transform(risk_kernel.KIND,payload,result)
            if encode(feature)!=row["feature"]:
                raise ValueError("invalid paired use")
            if row["node"]=="local":
                if j["worker"]!="hp-risk-lab" or digest([ident,result])!=row["receipt_sha"]:
                    raise ValueError("invalid local fallback")
                counts["local"]+=1
                continue
            if (row["validation"]!="verified" or row["worker"]!=j["worker"] or
                not row["worker"].startswith("volunteer-dedicated-"+row["node"]+"-") or
                row["finished"]!=j["finished"] or row["at"]<row["finished"] or
                not row["receipt_sha"]==row["sha"]==proof(j) or row["input_sha"]!=digest(payload)
                or row["result"]!=j["result"]):
                raise ValueError("invalid paired receipt")
            counts["remote"]+=1
            lane=groups.setdefault(label,dict(jobs=0,observations=0,delta_micro=[0]*len(values[0])))
            lane["jobs"]+=1
            lane["observations"]+=len(values)
            for i,v in enumerate(feature["delta_micro"]):
                lane["delta_micro"][i]+=v
            if label not in examples:
                examples[label]=dict(job=ident,window=batch,used_at=row["at"],**{
                    k:row[k] for k in ("assigned","started","ended","finished","input_sha","sha")})
    return dict(counts=dict(counts),remote=groups,examples=examples)


def build(root,before,now):
    from backend import cluster_compute
    from scripts import qpu_marginal
    from learning.netprob_study import report
    from learning.paired15 import report as pairs
    with closing(read(root,"dedicated-compute")) as d:
        start=d.execute("SELECT min(assigned) FROM receipts WHERE started IS NOT NULL").fetchone()[0]
        prior=d.execute("SELECT min(finished) FROM receipts").fetchone()[0]
    if not start:raise ValueError("no client metrics")
    # Equal complete intervals, no extrapolation over old downtime.
    window=min(int(start-prior),int(now-start-5),1800)
    state=cluster_compute.status(root)
    nodes=[{k:d.get(k) for k in ("online","slots","capacity","accepted","rejected","consumed","uses","measured",
        "cpu_seconds","reconciled","verified_24h")} for d in state["nodes"]]
    return dict(at=now,utc=dt.datetime.fromtimestamp(now,dt.timezone.utc).isoformat(),paper=True,
        prior=period(root,start-window,start),current=period(root,start,start+window),
        deployment=start,nodes=nodes,queue=state["queue"],proofs=check_sample(root,now),
        paired_proofs=paired_proofs(root,now),
        campaign=evaluate(root,before["at"],before["ledger"]["ledger"]["epoch_sha256"]),
        pairs=pairs(root,now),study=report(root),quantum=qpu_marginal.report(root,now),
        system=state["intelligence"].get("system",{}))


if __name__=="__main__":
    import argparse
    p=argparse.ArgumentParser()
    p.add_argument("baseline",type=Path)
    p.add_argument("output",type=Path)
    p.add_argument("--root",type=Path,default=Path("data/qunbit-v02"))
    a=p.parse_args()
    snap=build(a.root,json.loads(a.baseline.read_bytes()),time.time())
    a.output.write_text(json.dumps(snap,ensure_ascii=False,allow_nan=False,indent=2),encoding="utf-8")
    print({k:[snap[k][z] for z in ("seconds","remote","history","remote_history_pct")] for k in ("prior","current")})
    print(snap["proofs"]["verified"],snap["campaign"]["new"])

