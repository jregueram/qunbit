"""Dedicated worker protocol v2. No remote path for private data, orders or arbitrary code."""
import hashlib
import json
import math
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from backend import cooperative_compute as public, research_pool as research, pool_resources as pool
from scripts import quant_kernel as grid, risk_kernel as lab
from engines.inference import compute_queue as queue

VERSION="0.6.2"
# (work units, RAM MiB, max seconds, energy class, expected research use)
PROFILES={
    public.KIND:(1,64,30,1,"return_distribution"),
    # MobileBudget.context requires 1 GiB free before advertising the 2048-token runtime.
    pool.DIRECTION:(4,1024,pool.DIRECTION_LEASE,2,"prospective_direction_vs_persistence"),
    public.history.KIND:(2,96,30,1,"analogue_features"),
    research.NEWS:(2,96,30,1,"news_concentration"),
    grid.KIND:(5,256,60,3,"grid_stress"),
    lab.KIND:(3,96,30,1,"paired_or_regime"),
}


def spec(kind,p):
    units,ram,ttl,energy,use=PROFILES[kind]
    if kind == pool.DIRECTION:
        prompt = pool.forecast_prompt(p)
        if not prompt:
            raise ValueError("Entrada pública de dirección inválida")
        # UTF-8 upper bound on model input. The device validates the final templated input.
        return dict(kind=kind, complexity=units, priority=queue.PRIORITIES[kind], ram_mib=ram,
                    reasoning="mobile_direction_classifier", tokens=len(prompt.encode())+pool.TEMPLATE_RESERVE,
                    template_tokens=pool.TEMPLATE_RESERVE, output_tokens=8, safety_tokens=64,
                    timeout_s=ttl, horizon_s=300, max_attempts=pool.DIRECTION_ATTEMPTS,
                    devices=["cpu"], bytes=len(encode({"prompt": prompt}).encode()),
                    privacy="public_prompt_only", allowed_responses=list(pool.DIRECTIONS),
                    energy_class=energy, utility=use, expected_net_usd=None,
                    dependencies=["public_5m_returns", "negotiated_mobile_budget"])
    paired=kind==lab.KIND and p["task"]=="paired"
    return dict(kind=kind,complexity=units,priority=queue.PRIORITIES[kind],ram_mib=ram,
        reasoning="fixed_kernel",tokens=0,timeout_s=ttl,devices=["cpu"],
        bytes=len(encode(p).encode()),energy_class=energy,utility=use,expected_net_usd=None,
        dependencies=["mature_paired_marks" if paired else "frozen_public_inputs"])


def encode(x):
    return json.dumps(x,sort_keys=True,allow_nan=False,separators=(",",":"))


def digest(x):
    return hashlib.sha256(encode(x).encode()).hexdigest()


def budget(m,limit,profile=None):
    if not limit:return 0
    # v1 clients lack activity reports. Reserve intensive work for known AC,
    # an available temperature sensor and a genuinely idle desktop.
    if not m.get("protocol"):return limit
    if (m["cpu_pct"] or 0)>=95:return 0
    # A v2 dedicated refill worker yields to the owner via OS scheduling and
    # shorter, lighter batches. Interactive use alone need not disable three lanes.
    if (profile=="dedicated" and m.get("refill_v1") is True and m.get("protocol")==2
        and m.get("temp_c") is not None and m.get("cpu_pct") is not None
        and m.get("interactive") is not None and m.get("plugged") is not None):
        if m["cpu_pct"]>=90:return 1
        if m["cpu_pct"]>=80 or (not m["plugged"] and m["temp_c"]>=70):return min(limit,2)
        return min(limit,4) if not m["plugged"] else limit
    if m.get("interactive") is not False or m.get("temp_c") is None or (m["cpu_pct"] or 0)>=70:
        return 1
    if (profile=="dedicated" and m.get("protocol")==2 and m["plugged"] is False
        and (m["battery_pct"] or 0)>10 and m["temp_c"]<70
        and m["cpu_pct"] is not None and m["cpu_pct"]<50):
        # Without negotiated refill only light batches are safe on battery.
        return min(limit,4)
    if m["plugged"] is not True:
        return min(limit,2 if (m["battery_pct"] or 0)>35 else 1)
    return limit


def route(profile,m,slot,slots):
    # The negotiated worker measures activity, heat and battery again before
    # each refill. Never send grids to a battery client with incomplete data.
    battery=(m.get("plugged") is False and m.get("protocol")==2 and m.get("refill_v1") is True
        and m.get("interactive") is False and (m.get("battery_pct") or 0)>10
        and m.get("temp_c") is not None and m["temp_c"]<70
        and m.get("cpu_pct") is not None and m["cpu_pct"]<70
        and m.get("rtt_ms") is not None and m["rtt_ms"]<1500
        and (m.get("last_batch_ms") or 0)<12000)
    heavy=(profile=="dedicated" and m.get("quant_grid_v1") is True and m["free_mib"]>=1024
        and 0<=slot<min(4,slots) and (m["plugged"] is True or battery) and m["temp_c"] is not None and m["temp_c"]<78
        and m.get("interactive",False) is False and (m["cpu_pct"] or 0)<70)
    lab_ok=(profile=="dedicated" and m.get("risk_lab_v1") is True and m.get("protocol")==2
        and m["free_mib"]>=768 and (m.get("rtt_ms") or 0)<4000)
    # Rotate the single slot, prioritise latency-sensitive summaries over backlogs.
    return dict(research_v1=True,cpu_class="extended",quant_grid_v1=heavy,risk_lab_v1=lab_ok,
                lab_first=lab_ok and (slot==slots-1 if slots>1 else int(time.time()//5)%2==0),
                dedicated_fast=m.get("protocol")==2,capacity_mib=(m["free_mib"]-256)//max(1,slots),
                transfer_limit=16000 if (m.get("rtt_ms") or 0)<1500 else 4096)


def admit(kind,p,profile):
    if kind not in PROFILES:return False
    if kind == pool.DIRECTION:
        if not isinstance(profile,dict) or not pool.may_assign(kind,p,profile):return False
        telemetry = profile.get("telemetry") or {}
        if not isinstance(telemetry,dict):return False
        free = telemetry.get("free_ram_mib")
        if free is not None and (type(free) is not int or free < PROFILES[kind][1]):return False
        if telemetry.get("concurrency") == 0:return False
        if profile.get("fresh") is False:return False
    if not profile.get("dedicated_fast"):return True
    meta=spec(kind,p)
    return meta["ram_mib"]<=profile["capacity_mib"] and meta["bytes"]<=profile["transfer_limit"]


SCHEMA=(
    """CREATE TABLE IF NOT EXISTS offers(job TEXT,attempt TEXT,node TEXT,assigned REAL,
        spec TEXT,capacity TEXT,PRIMARY KEY(job,attempt))""",
    """CREATE TABLE IF NOT EXISTS receipts(job TEXT PRIMARY KEY,node TEXT NOT NULL,worker TEXT,
        kind TEXT,created REAL,assigned REAL,started REAL,ended REAL,finished REAL,usage TEXT,
        input_sha TEXT,result TEXT,sha TEXT,validation TEXT,source TEXT)""",
    "CREATE INDEX IF NOT EXISTS receipts_by_node ON receipts(node,finished)",
    """CREATE TABLE IF NOT EXISTS rejected(node TEXT,job TEXT,proof TEXT,reason TEXT,at REAL,
        PRIMARY KEY(node,job,proof))""",
    """CREATE TABLE IF NOT EXISTS used(job TEXT PRIMARY KEY,node TEXT,consumer TEXT,
        feature TEXT,at REAL,receipt_sha TEXT)""",
    "CREATE INDEX IF NOT EXISTS used_by_node ON used(node,at)",
    """CREATE TABLE IF NOT EXISTS derived(job TEXT PRIMARY KEY,parent TEXT,scope TEXT,at REAL)""",
    """CREATE TABLE IF NOT EXISTS sync_state(k TEXT PRIMARY KEY,t REAL,job TEXT)""",
    """CREATE TABLE IF NOT EXISTS measured_usage(node TEXT PRIMARY KEY,
        measured INTEGER NOT NULL,cpu_us INTEGER NOT NULL,reconciled INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS by_consumer(node TEXT,consumer TEXT,n INTEGER,
        PRIMARY KEY(node,consumer))""",
    """CREATE TABLE IF NOT EXISTS pending_use(job TEXT PRIMARY KEY,finished REAL)""",
    "CREATE INDEX IF NOT EXISTS pending_use_time ON pending_use(finished,job)",
    """CREATE TRIGGER IF NOT EXISTS accept_new AFTER INSERT ON receipts BEGIN
        UPDATE nodes SET accepted=accepted+1 WHERE id=NEW.node;
        INSERT INTO measured_usage VALUES(NEW.node,NEW.started IS NOT NULL,
            coalesce(json_extract(NEW.usage,'$.cpu_us'),0),NEW.source='reconciled')
        ON CONFLICT(node) DO UPDATE SET measured=measured+excluded.measured,
            cpu_us=cpu_us+excluded.cpu_us,reconciled=reconciled+excluded.reconciled;
        INSERT OR IGNORE INTO pending_use VALUES(NEW.job,NEW.finished);
        END""",
    """CREATE TRIGGER IF NOT EXISTS consume_new AFTER INSERT ON used BEGIN
        INSERT INTO by_consumer VALUES(NEW.node,NEW.consumer,1)
        ON CONFLICT(node,consumer) DO UPDATE SET n=n+1;
        DELETE FROM pending_use WHERE job=NEW.job;
        END"""
)


def setup(db):
    for q in SCHEMA:db.execute(q)


def migrate(db):
    # Run exactly once under the registry write lock. Cascades count insertions,
    # never network attempts. The queue and evidence tables remain authoritative.
    if db.execute("SELECT 1 FROM sync_state WHERE k='metrics-v2'").fetchone():return
    db.execute("""INSERT OR REPLACE INTO measured_usage SELECT node,count(started),
        coalesce(sum(json_extract(usage,'$.cpu_us')),0),sum(source='reconciled')
        FROM receipts GROUP BY node""")
    db.execute("INSERT OR REPLACE INTO by_consumer SELECT node,consumer,count(*) FROM used GROUP BY node,consumer")
    db.execute("""INSERT OR IGNORE INTO pending_use SELECT r.job,r.finished FROM receipts r
        LEFT JOIN used u ON u.job=r.job WHERE u.job IS NULL""")
    db.execute("UPDATE nodes SET accepted=(SELECT count(*) FROM receipts WHERE node=nodes.id)")
    db.execute("INSERT INTO sync_state VALUES('metrics-v2',?,'')",(time.time(),))


def offered(db,nid,job,m):
    db.execute("INSERT OR IGNORE INTO offers VALUES(?,?,?,?,?,?)",
        (job["id"],digest(job["token"]),nid,time.time(),encode(spec(job["kind"],job["payload"])),encode(m)))


def sane_usage(u):
    return (isinstance(u,dict) and set(u)=={"start","end","cpu_us","rss_kib","elapsed_us"}
        and all(type(u[k]) is int and 0<=u[k]<=hi for k,hi in [
            ("cpu_us",60000000),("rss_kib",2**31),("elapsed_us",60000000)])
        and all(type(u[k]) in (float,int) and math.isfinite(u[k]) for k in ("start","end"))
        and 0<=u["end"]-u["start"]<=65 and abs(time.time()-u["end"])<=180)


def proof(row):
    return digest([row["id"],row["worker"],row["kind"],json.loads(row["payload"]),json.loads(row["result"]),row["finished"]])


def record(db,row,nid,usage=None,source="fresh"):
    claim=db.execute("SELECT assigned FROM offers WHERE job=? AND attempt=? AND node=?",
                     (row["id"],digest(row["token"]),nid)).fetchone()
    if not sane_usage(usage):usage={}
    sha=proof(row)
    db.execute("INSERT OR IGNORE INTO receipts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (row["id"],nid,row["worker"],row["kind"],row["created"],claim[0] if claim else None,
         usage.get("start"),usage.get("end"),row["finished"],encode(usage),digest(json.loads(row["payload"])),
         row["result"],sha,"verified",source))
    return sha


def accept(db,root,nid,worker,item):
    with closing(queue.connect(root)) as jobs:
        row=jobs.execute("""SELECT * FROM jobs WHERE id=? AND worker=? AND owner=? AND state='completed'""",
                         (item["id"],worker,public.POOL)).fetchone()
    if not row or encode(item["result"])!=encode(json.loads(row["result"])):raise ValueError("unverified")
    sha=record(db,row,nid,item.get("usage"))
    return sha


def reject(db,nid,item,reason):
    key=item.get("id")
    if not isinstance(key,str) or not re.fullmatch("[0-9a-f]{32}",key):return
    db.execute("INSERT OR IGNORE INTO rejected VALUES(?,?,?,?,?)",
        (nid,key,digest([str(item.get("token"))[:64],item.get("result")]),reason,time.time()))


def verify(row):
    k=row["kind"];p=json.loads(row["payload"]);a=json.loads(row["result"])
    if k==grid.KIND:return grid.admissible(p) and grid.verify(p,a,full=True)
    if k==lab.KIND:return lab.valid(k,p,a)
    if k==public.KIND:return public.valid_result(k,p,a)
    if k==pool.DIRECTION:return pool.accepted(k,p,a)
    return research.valid(k,p,a)


def validate_backlog(root,limit=64):
    """Replay gaps after upgrades/crashes, off the request path. Never invent resource samples."""
    from backend.cluster_compute import registry
    with registry(root) as db:
        state=db.execute("SELECT t,job FROM sync_state WHERE k='legacy'").fetchone()
        last,key=tuple(state) if state else (0,"")
        nodes={r[0] for r in db.execute("SELECT id FROM nodes")}
    with closing(queue.connect(root)) as jobs:
        rows=jobs.execute("""SELECT * FROM jobs WHERE owner=? AND state='completed'
            AND finished>=? AND (finished>? OR id>?) AND worker GLOB 'volunteer-dedicated-*'
            ORDER BY finished,id LIMIT ?""",(public.POOL,last,last,key,limit)).fetchall()
    if not rows:return 0
    with registry(root) as db:
        missing=[r for r in rows if not db.execute("SELECT 1 FROM receipts WHERE job=?",(r["id"],)).fetchone()]
    batch=[]
    for r in missing:
        m=re.fullmatch(r"volunteer-dedicated-([0-9a-f]{24})-[0-7]",r["worker"])
        if not m or m[1] not in nodes:continue
        try:ok=bool(r["token"]) and verify(r)
        except (TypeError,KeyError,IndexError,ValueError,ArithmeticError):ok=False
        batch.append((r,m[1],ok))
    with registry(root) as db:
        for r,nid,ok in batch:
            if ok:record(db,r,nid,source="reconciled")
            else:reject(db,nid,dict(id=r["id"],result=r["result"]),"replay")
        db.execute("INSERT OR REPLACE INTO sync_state VALUES('legacy',?,?)",(rows[-1]["finished"],rows[-1]["id"]))
    return len(rows)


def counters(db,nid,now):
    counts=dict(db.execute("SELECT consumer,n FROM by_consumer WHERE node=?",(nid,)))
    result=db.execute("""SELECT accepted,
        (SELECT count(*) FROM receipts WHERE node=id AND finished>=?),u.cpu_us,
        coalesce(u.measured,0),u.reconciled FROM nodes LEFT JOIN measured_usage u ON u.node=id
        WHERE id=?""",(now-3600,nid)).fetchone()
    return dict(accepted=result[0],accepted_1h=result[1] or 0,cpu_seconds=round((result[2] or 0)/1e6,4) if result[3] else None,
                measured=result[3],reconciled=result[4] or 0,consumed=sum(counts.values()),uses=counts,
                rejected=db.execute("SELECT count(*) FROM rejected WHERE node=?",(nid,)).fetchone()[0])

