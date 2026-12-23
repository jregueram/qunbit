"""Bounded, shadow-only market research on verified IBM Open Plan hardware."""
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import time

from agents.quantum_allocation import LEGACY_TARGETS, assess
from backend.authority import exclusive
from engines.quantum.ibm_provider import IBMOpen, MAX_SECONDS, SHOTS, ReserveProtected
from paper_trading.v2_market import BAR_SECONDS

PROTOCOL = "public-market-qpu-batch-v1"
FOLDER = "qpu-market-pool"
INTERVAL = 1800
MAX_MARKETS = 8
RESERVE = 120
ROLLING_CAP = 120
COOLDOWN = 6 * 3600
CYCLE_LOCK = "market-worker"
SCHEMA = """
CREATE TABLE IF NOT EXISTS screens (
 slot INTEGER PRIMARY KEY, formed REAL NOT NULL, cursor TEXT NOT NULL, examined INTEGER NOT NULL,
 candidates TEXT NOT NULL, snapshot_hash TEXT NOT NULL, status TEXT NOT NULL, remaining REAL);
CREATE TABLE IF NOT EXISTS jobs (
 tag TEXT PRIMARY KEY,slot INTEGER NOT NULL UNIQUE,reserved REAL NOT NULL,state TEXT NOT NULL,
 job_id TEXT,backend TEXT,received REAL,used_seconds REAL,result TEXT);
CREATE TABLE IF NOT EXISTS readout_receipts (
 tag TEXT PRIMARY KEY, observed_at REAL NOT NULL, provider_finished TEXT, previous_local_timestamp REAL);
"""


def readonly(path):
    connection = sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=.4)
    connection.execute("PRAGMA query_only=ON")
    return connection


def stable(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def recent_public_markets(directory, now):
    """Use only public job identifiers as hints, never a device's result."""
    path = directory / "compute-queue.sqlite3"
    if not path.is_file():
        return []
    try:
        with closing(readonly(path)) as db:
            rows = db.execute(
                "SELECT payload FROM (SELECT payload,kind,created FROM jobs "
                "ORDER BY rowid DESC LIMIT 96) WHERE kind='public_history_5m_v1' "
                "AND created BETWEEN ? AND ?", (now-BAR_SECONDS, now)).fetchall()
    except sqlite3.Error:
        return []
    keys = {}
    for raw, in rows:
        try:
            item = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(item, dict):
            continue
        key, end = item.get("instrument"), item.get("end")
        if (type(end) is int and 0 <= now-end < BAR_SECONDS and
                isinstance(key, str) and len(key) <= 64 and
                key.startswith(("kraken:", "gate:", "mexc:"))):
            keys[key] = None
    return list(keys)[:24]


def snapshot(directory, now, cursor):
    path = directory/"universe-strategy.sqlite3"
    if not path.is_file():
        return cursor, 0, []
    recent = recent_public_markets(directory, now)
    with closing(readonly(path)) as bars:
        bars.execute("BEGIN")
        # A bounded series of seeks uses the (market, close_at) index without scanning the catalogue.
        rotated = []
        for _ in range(64):
            row = bars.execute("SELECT market FROM bars WHERE market>? ORDER BY market LIMIT 1", (cursor,)).fetchone()
            if row is None:
                cursor = ""
                break
            cursor = row[0]
            rotated.append(cursor)
        # Recently screened proposal symbols complement the rotating universe.
        hot = [row[0] for row in bars.execute(
            "SELECT market FROM entry_probes WHERE due BETWEEN ? AND ? ORDER BY due DESC LIMIT 16",
            (now-6*3600, now+900))]
        markets = list(dict.fromkeys(rotated+hot+recent))
        eligible = []
        for symbol in markets:
            if not isinstance(symbol, str) or len(symbol)>96:
                continue
            rows = bars.execute("SELECT close_at,close_price,known FROM bars WHERE market=? AND close_at<=? "
                                "AND known<=? ORDER BY close_at DESC LIMIT 12",(symbol,now,now)).fetchall()[::-1]
            segment = []
            for row in rows:
                if segment and row[0]-segment[-1][0]!=BAR_SECONDS:
                    segment.clear()
                segment.append(row)
            if len(segment)<3 or segment[-1][0] < now-BAR_SECONDS-30:
                continue
            opinion=assess(segment, now, LEGACY_TARGETS)
            if not opinion.get("probabilities"):
                continue
            ins=hashlib.sha256(stable([symbol,segment]).encode()).hexdigest()
            eligible.append(dict(market=symbol,input_hash=ins,bar_count=len(segment),last_close=segment[-1][0],
                                 known=max(x[2] for x in segment),spec={k:opinion[k] for k in
                                 ("energies","probabilities","gamma","beta")}))
    # A previous bar in its grace period must not expire a whole fresh batch.
    current = [x for x in eligible if now-x["last_close"] < BAR_SECONDS]
    if current:
        eligible = current
    # Rotate fairly amongst usable inputs without ranking on any future quantity.
    eligible.sort(key=lambda x:hashlib.sha256(f"{int(now)//INTERVAL}:{x['market']}".encode()).digest())
    return cursor,len(markets),eligible[:MAX_MARKETS]


def supplemental_offers(directory, now):
    """Re-use the same frozen market inputs for the Spark-only research queue."""
    from engines.quantum.free_pool import Proposal
    path=Path(directory)/FOLDER/"market.sqlite3"
    if not path.is_file():
        return []
    try:
        with closing(readonly(path)) as db:
            row=db.execute("SELECT slot,formed,candidates,snapshot_hash FROM screens "
                           "WHERE formed<=? AND formed>? ORDER BY slot DESC LIMIT 1", (now,now-INTERVAL)).fetchone()
        if not row:
            return []
        slot,formed,raw,digest=row
        items=json.loads(raw)
        if hashlib.sha256(stable([PROTOCOL,slot,items]).encode()).hexdigest()!=digest:
            return []
        return [Proposal(hashlib.sha256(stable([PROTOCOL,slot,item["input_hash"]]).encode()).hexdigest(),
                         item["market"],False,formed+INTERVAL,item["spec"]) for item in items]
    except (OSError,sqlite3.Error,ValueError,KeyError):
        return []


def has_priority_work(directory):
    path=directory/"qpu-evidence.sqlite3"
    if not path.exists():
        return False
    with closing(readonly(path)) as conn:
        return bool(conn.execute("SELECT 1 FROM jobs WHERE status IN "
            "('pending','submitted','submitting','reserved','submission_unknown','unknown') LIMIT 1").fetchone())


def enabled(directory):
    try:
        return json.loads((directory/"quantum-policy.json").read_bytes()).get("ibm_open") is True
    except (OSError,ValueError,AttributeError):
        return False


def classify(histograms, candidates):
    if not isinstance(histograms,list) or len(histograms)!=len(candidates):
        raise ValueError("incomplete physical batch")
    metrics=[]
    for hist,candidate in zip(histograms,candidates):
        energies=candidate["spec"]["energies"]
        if (not isinstance(hist,dict) or not hist or
                any(not isinstance(k,str) or len(k)!=2 or set(k)-set("01") or type(v) is not int or v<0 for k,v in hist.items())
                or sum(hist.values())!=SHOTS):
            raise ValueError("invalid physical histogram")
        floor=min(energies)
        modes=[int(k,2) for k,v in hist.items() if v==max(hist.values())]
        probs=candidate["spec"]["probabilities"]
        metrics.append(dict(market=candidate["market"],input_hash=candidate["input_hash"],counts=hist,
            exact_min_energy=floor,classical_optima=[i for i,e in enumerate(energies) if e==floor],
            physical_mode=modes[0] if len(modes)==1 else None,
            physical_expected_regret=sum(v*(energies[int(k,2)]-floor)/SHOTS for k,v in hist.items()),
            simulated_expected_regret=sum(p*(e-floor) for e,p in zip(energies,probs))))
    return metrics


def settle(db, active, factory, clock):
    tag,state,job_id,backend,slot=active
    provider=factory()
    if not job_id:
        found=provider.find(tag)
        if not found:
            return "awaiting_reconciliation"
        job_id,backend=found
        with db:db.execute("UPDATE jobs SET state='pending',job_id=?,backend=? WHERE tag=?",(job_id,backend,tag))
    outcome=provider.poll(job_id,backend,tag)
    now=clock()
    if outcome[0]=="pending":
        return "pending"
    if outcome[0]!="completed":
        with db:db.execute("UPDATE jobs SET state='failed',received=? WHERE tag=?",(now,tag))
        return "failed"
    samples=json.loads(db.execute("SELECT candidates FROM screens WHERE slot=?",(slot,)).fetchone()[0])
    used=outcome[3] if len(outcome)>3 else None
    if type(used) not in (int,float) or not math.isfinite(used) or used<0:
        used=None
    try:
        results=classify(outcome[1],samples)
        state="completed"
    except (TypeError,ValueError):
        results=[]
        state="invalid_readout"
    with db:
        previous=db.execute("SELECT received FROM jobs WHERE tag=?", (tag,)).fetchone()[0]
        db.execute("UPDATE jobs SET state=?,received=?,used_seconds=?,result=? WHERE tag=?",
                   (state,now,used,stable(results),tag))
        stamp=outcome[2] if len(outcome)>2 and isinstance(outcome[2],str) else None
        db.execute("INSERT OR REPLACE INTO readout_receipts VALUES(?,?,?,?)",(tag,now,stamp,previous))
    return state


def cycle(directory, *, clock=time.time, factory=IBMOpen):
    directory=Path(directory)
    now=clock()
    private=directory/FOLDER
    private.mkdir(exist_ok=True,parents=True)
    # Independent shadow ledger. No writes to orders, votes, the operational QPU ledger or training labels.
    with exclusive(private/CYCLE_LOCK), closing(sqlite3.connect(private/"market.sqlite3",timeout=1)) as db:
        db.executescript(SCHEMA)
        active=db.execute("SELECT tag,state,job_id,backend,slot FROM jobs WHERE state IN ('reserved','pending','unknown') ORDER BY reserved LIMIT 1").fetchone()
        if active:
            if not enabled(directory):return "disabled_pending"
            return settle(db,active,factory,clock)
        slot=int(now)//INTERVAL*INTERVAL
        if db.execute("SELECT 1 FROM screens WHERE slot=?",(slot,)).fetchone():
            return "already_screened"
        last=db.execute("SELECT cursor FROM screens ORDER BY slot DESC LIMIT 1").fetchone()
        cursor,examined,items=snapshot(directory,now,last[0] if last else "")
        digest=hashlib.sha256(stable([PROTOCOL,slot,items]).encode()).hexdigest()
        with db:db.execute("INSERT INTO screens VALUES(?,?,?,?,?,?,?,NULL)",(slot,now,cursor,examined,stable(items),digest,"screened"))
        def stop(reason):
            with db:db.execute("UPDATE screens SET status=? WHERE slot=?",(reason,slot))
            return reason
        if not items:return stop("no_fresh_markets")
        if not enabled(directory):return stop("ibm_open_not_enabled")
        if has_priority_work(directory):return stop("priority_queue")
        reservations=db.execute("SELECT reserved,used_seconds FROM jobs WHERE reserved>? AND reserved<=?",(now-28*86400,now)).fetchall()
        if any(now-at<COOLDOWN for at,_ in reservations):return stop("cooldown")
        if sum(used if used is not None else MAX_SECONDS for _,used in reservations)+MAX_SECONDS>ROLLING_CAP:
            return stop("research_budget_limit")
        try:
            provider=factory()
            previous=db.execute("SELECT backend FROM jobs WHERE state='completed' ORDER BY reserved DESC LIMIT 1").fetchone()
            if previous and isinstance(provider,IBMOpen):
                provider.prefer_alternate(previous[0])
            left=provider.connection_probe()
        except Exception:
            return stop("free_quota_unverified")
        if type(left) not in (float,int) or not math.isfinite(left) or left<0:
            return stop("free_quota_unverified")
        with db:db.execute("UPDATE screens SET remaining=? WHERE slot=?",(left,slot))
        if left < RESERVE+MAX_SECONDS:return stop("reserve_protected")
        # Recheck freshness after provider initialization; the acquisition may have been slow.
        submitted_at=clock()
        if submitted_at >= min(i["last_close"] for i in items)+BAR_SECONDS+30:
            return stop("snapshot_expired")
        if has_priority_work(directory):return stop("priority_queue")
        tag="qunbit-market-"+digest[:36]
        with db:db.execute("INSERT INTO jobs(tag,slot,reserved,state) VALUES(?,?,?,'reserved')",(tag,slot,submitted_at))
        try:
            job_id,backend=provider.submit(tag,[i["spec"] for i in items], reserve_seconds=RESERVE)
            if not isinstance(job_id,str) or not job_id or not isinstance(backend,str) or not backend:
                raise ValueError("missing remote identity")
        except ReserveProtected:
            with db:db.execute("UPDATE jobs SET state='not_submitted',used_seconds=0 WHERE tag=?", (tag,))
            return stop("reserve_protected")
        except Exception:
            with db:db.execute("UPDATE jobs SET state='unknown' WHERE tag=?",(tag,))
            return stop("awaiting_reconciliation")
        with db:
            db.execute("UPDATE jobs SET state='pending',job_id=?,backend=? WHERE tag=?",(job_id,backend,tag))
            db.execute("UPDATE screens SET status='submitted' WHERE slot=?",(slot,))
        return "submitted"


def market_pool_status(directory, now=None):
    directory=Path(directory)
    now=time.time() if now is None else now
    out=dict(protocol=PROTOCOL,state="awaiting_screen",scope="shadow_market_analysis",as_of=now,markets=[],providers=[],
             completed=0,jobs=0,latest=None,order_authority=False,ai_tokens_used=0,
             quota_policy=dict(provider="IBM Open",max_job_s=MAX_SECONDS,reserve_s=RESERVE,
                              research_cap_28d_s=ROLLING_CAP,min_interval_s=COOLDOWN,max_circuits=MAX_MARKETS,shots_per_circuit=SHOTS))
    source=directory/"quantum-free-pool-status.json"
    try:
        raw=json.loads(source.read_bytes())
        out["provider_status_at"]=raw.get("updated_at")
        out["providers"]=[{k:x.get(k) for k in ("provider","state","backend","job_id","ready","received_at","shots")} for x in raw.get("providers",[])]
    except (OSError,ValueError,AttributeError):
        pass
    path=directory/FOLDER/"market.sqlite3"
    if not path.is_file():return out
    try:
        with closing(readonly(path)) as db:
            db.execute("BEGIN")
            row=db.execute("SELECT slot,formed,examined,candidates,status,remaining FROM screens ORDER BY slot DESC LIMIT 1").fetchone()
            if row:
                items=json.loads(row[3])
                out.update(state=row[4],screen_state=row[4],screen_slot=row[0],screened_at=row[1],examined=row[2],markets=[x["market"] for x in items],
                           quota_verified_seconds=row[5],quota_checked_slot=row[0] if row[5] is not None else None)
            out["jobs"],out["completed"],out["reservations"]=db.execute("SELECT count(job_id),coalesce(sum(state='completed'),0),count(*) FROM jobs").fetchone()
            result=db.execute("SELECT tag,state,backend,job_id,reserved,received,used_seconds,result,slot FROM jobs ORDER BY reserved DESC LIMIT 1").fetchone()
            if result:
                if row and row[0] == result[8]:
                    out["state"]=result[1]
                times=db.execute("SELECT observed_at,provider_finished FROM readout_receipts WHERE tag=?", (result[0],)).fetchone() if db.execute("SELECT 1 FROM sqlite_master WHERE name='readout_receipts'").fetchone() else None
                out["latest"]=dict(tag=result[0],slot=result[8],state=result[1],backend=result[2],job_id=result[3],submitted_at=result[4],
                                   received_at=result[5],provider_finished=times[1] if times else None,used_seconds=result[6],comparisons=json.loads(result[7] or "[]"))
    except (OSError,sqlite3.Error,ValueError):
        out["state"]="read_unavailable"
    return out
