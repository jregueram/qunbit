"""Owner-local shadow observations. Read-only access to the order and market journals."""
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sqlite3

from engines.quantum.expansion_dispatch import DB, digest, encode

ARCHIVE = """CREATE TABLE IF NOT EXISTS proposal_archive(
 source_row INTEGER PRIMARY KEY, proposal TEXT, formed REAL, archived REAL, market TEXT, action TEXT, side TEXT,
 record_hash TEXT, body TEXT);
CREATE INDEX IF NOT EXISTS archive_market ON proposal_archive(market,formed);
CREATE TABLE IF NOT EXISTS research_inputs(
 experiment TEXT,market TEXT,received REAL,expires REAL,physical TEXT,remote TEXT,regret REAL,disagrees INTEGER,
 source TEXT,PRIMARY KEY(experiment,market,physical,remote));
CREATE TABLE IF NOT EXISTS legacy_first_seen(job TEXT PRIMARY KEY,observed REAL);
CREATE INDEX IF NOT EXISTS research_asof ON research_inputs(market,received);
"""
ARM="physical-regret-paper-shadow-v1"
PLANS="""CREATE TABLE IF NOT EXISTS physical_shadow_plans(
 signal TEXT PRIMARY KEY,sealed REAL,market TEXT,baseline TEXT,challenger TEXT,experiment TEXT,
 received REAL,regret REAL,policy TEXT,reason TEXT) WITHOUT ROWID"""


def read(path):
    db=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=.2)
    db.execute("PRAGMA query_only=ON")
    return db


def archive(directory,db,now):
    path=directory/"qwen-final.sqlite3"
    if not path.exists():return
    last=db.execute("SELECT coalesce(max(source_row),0) FROM proposal_archive").fetchone()[0]
    with closing(read(path)) as source:
        rows=source.execute("SELECT rowid,id,at,body FROM decision_history WHERE rowid>? ORDER BY rowid LIMIT 128",(last,)).fetchall()
    for seq,proposal,at,raw in rows:
        record=json.loads(raw)
        db.execute("INSERT OR IGNORE INTO proposal_archive VALUES(?,?,?,?,?,?,?,?,?)",
            (seq,proposal,at,now,record.get("market"),record.get("action"),record.get("side"),
             sha256(raw.encode()).hexdigest(),raw))


def measurements(directory):
    """Accept only identified hardware plus a frozen, integrity-checked circuit and a verified histogram."""
    from engines.quantum.market_pool import FOLDER, PROTOCOL, classify, stable
    from engines.quantum.provider_live import job_ok,physical_backend
    ibm=directory/FOLDER/"market.sqlite3"
    if ibm.is_file():
        legacy={}
        if (directory/DB).is_file():
            with closing(read(directory/DB)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='legacy_first_seen'").fetchone():
                    legacy=dict(db.execute("SELECT job,observed FROM legacy_first_seen"))
        with closing(read(ibm)) as db:
            rows=db.execute("""SELECT s.slot,s.formed,s.candidates,s.snapshot_hash,j.reserved,j.received,j.backend,j.job_id,j.result,r.observed_at
                FROM jobs j JOIN screens s USING(slot) LEFT JOIN readout_receipts r ON r.tag=j.tag AND r.observed_at=j.received
                WHERE j.state='completed' AND s.formed<=j.reserved AND j.received>=j.reserved""").fetchall()
        for slot,formed,raw,h,res,received,backend,job,results,observed_at in rows:
            if observed_at is None:
                if job not in legacy:continue
                received=max(received,legacy[job])
            items=json.loads(raw)
            if (not re.fullmatch(r"ibm_[a-z0-9_]+",backend or "") or "simulator" in backend
                    or not re.fullmatch(r"[a-z0-9]{20,32}",job or "") or sha256(stable([PROTOCOL,slot,items]).encode()).hexdigest()!=h):
                continue
            results=json.loads(results)
            if classify([x["counts"] for x in results],items)!=results:continue
            for item,observed in zip(items,results):
                if not item["last_close"]<=item["known"]<=formed:continue
                spec=dict(item["spec"],last_close_utc=datetime.fromtimestamp(item["last_close"],timezone.utc).isoformat())
                yield (("IBM",backend,job,item["market"],received,item["input_hash"],spec,observed["counts"],ibm.name if observed_at is not None else "IBM-legacy-first-seen"),
                       formed+1800)
    old=directory/"qpu-multiproveedor/evidence.sqlite3"
    if old.is_file():
        with closing(read(old)) as db:
            rows=db.execute("""SELECT provider,backend,job_id,instrument,created,received,expires,input_hash,spec,counts,quality
                FROM work WHERE state IN ('late','received') AND weekly=0 AND created<=received AND counts IS NOT NULL""").fetchall()
        for provider,backend,job,symbol,formed,received,expires,h,spec,counts,quality in rows:
            if not job_ok(provider,job) or not physical_backend(provider,backend) or not re.fullmatch("[0-9a-f]{64}",h):continue
            from engines.quantum.free_pool import numeric_spec
            spec=numeric_spec(json.loads(spec)); counts=json.loads(counts)
            q=json.loads(quality or "{}")
            if q.get("shots")!=sum(counts.values()) or q.get("reason")=="invalid_readout":continue
            # This protocol freezes nonweekly inputs no later than their creation.
            spec["last_close_utc"]=datetime.fromtimestamp(formed,timezone.utc).isoformat()
            yield ((provider,backend,job,symbol,received,h,spec,counts,"qpu-multiproveedor/evidence.sqlite3"),expires)
    path=directory/DB
    if path.is_file():
        with closing(read(path)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='market_questions'").fetchone():return
            rows=db.execute("""SELECT r.experiment,r.route,r.physical_id,r.remote_id,m.market,m.cutoff,r.received,r.deadline,
                 m.spec,r.receipt FROM reservations r JOIN market_questions m ON r.experiment=m.id
                 WHERE r.rights_research=1 AND r.mode='physical' AND r.state IN ('late','completed')
                 AND m.cutoff<=r.created AND r.created<=r.received""").fetchall()
        for exp,route,hardware,job,symbol,formed,received,expires,spec,receipt in rows:
            info=json.loads(receipt)
            if info.get("provider_id")!=job or info.get("physical_id")!=hardware:continue
            counts=info.get("result",{}).get("counts")
            if not isinstance(counts,dict):continue
            spec=json.loads(spec)
            spec["last_close_utc"]=datetime.fromtimestamp(formed,timezone.utc).isoformat()
            yield ((route,hardware,job,symbol,received,exp,spec,counts,DB),expires)


def collect(directory,db,now):
    from learning.physical_histograms import features
    db.executescript(ARCHIVE)
    archive(directory,db,now)
    legacy_path=directory/"qpu-market-pool/market.sqlite3"
    if legacy_path.is_file():
        with closing(read(legacy_path)) as src:
            legacy=src.execute("SELECT job_id FROM jobs WHERE state='completed' AND received<=?",(now,)).fetchall()
        db.executemany("INSERT OR IGNORE INTO legacy_first_seen VALUES(?,?)",[(r[0],now) for r in legacy if r[0]])
        db.commit()  # The read-only connection below sees the durable observation time.
    for rec,expires in measurements(directory):
        if rec[4]>now:continue
        try: features(rec)
        except (TypeError,ValueError,KeyError):continue
        provider,physical,job,symbol,received,key,spec,counts,source=rec
        energies=spec["energies"]; low=min(energies); spread=max(energies)-low
        if not math.isfinite(spread) or spread<=0:continue
        shots=sum(counts.values())
        regret=sum(n*(energies[int(k,2)]-low) for k,n in counts.items())/(shots*spread)
        modes=[int(k,2) for k,n in counts.items() if n==max(counts.values())]
        disagreement=int(all(energies[i]>low+1e-12 for i in modes))
        db.execute("""INSERT INTO research_inputs VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(experiment,market,physical,remote)
                   DO UPDATE SET source=excluded.source WHERE research_inputs.received=excluded.received AND research_inputs.source!=excluded.source""",
                   (key,symbol,received,expires,physical,job,regret,disagreement,source))


def freeze(db,directory,signal,market,proposed,sealed,vote):
    """Freeze the ablation in the same transaction as the prospective committee ballot."""
    db.execute(PLANS)
    sample=None
    path=Path(directory)/DB
    if path.is_file():
        try:
            with closing(read(path)) as study:
                # As-of proposal time, with a short, predeclared freshness horizon.
                sample=study.execute("""SELECT experiment,received,regret,disagrees FROM research_inputs
                    WHERE market=? AND received BETWEEN ? AND ? ORDER BY received DESC,experiment,physical LIMIT 1""",
                    (market,proposed-900,proposed)).fetchone()
        except sqlite3.Error: pass
    eligible=sample is not None
    reject=eligible and sample[2]>=.5 and sample[3]==1
    db.execute("INSERT OR IGNORE INTO physical_shadow_plans VALUES(?,?,?,?,?,?,?,?,?,?)",
        (signal,sealed,market,vote,"WAIT" if reject else vote,sample[0] if eligible else None,
         sample[1] if eligible else None,sample[2] if eligible else None,ARM,
         "quality_abstain" if reject else ("within_threshold" if eligible else "no_fresh_measurement")))


def economic(directory,now):
    from learning.team_postseal import result
    path=Path(directory)/"universe-strategy.sqlite3"
    out=dict(policy=ARM,scope="paired_representative_buy_15m",plans=0,covered=0,priced=0,changed=0,
             matched_incremental_chf=None,baseline_net_chf=None,challenger_net_chf=None,arms={},days={},promoted=False)
    if not path.is_file():return out
    with closing(read(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='physical_shadow_plans'").fetchone():return out
        plans={r[0]:r[1:] for r in db.execute("""SELECT signal,market,baseline,challenger,experiment,sealed FROM physical_shadow_plans
                    WHERE policy=? AND sealed<=?""",(ARM,now))}
        out.update(plans=len(plans),covered=sum(r[3] is not None for r in plans.values()))
        by_arm={k:dict(net=0,peak=0,drawdown=0,turnover=0,volume={}) for k in ("baseline","challenger")}
        def pair(signal,net,capital,exit_gross,sealed):
            if signal not in plans:return
            market,base,test,question,original=plans[signal]
            if original!=sealed:return
            out["priced"]+=1;out["changed"]+=int(base!=test)
            day=datetime.fromtimestamp(sealed,timezone.utc).date().isoformat()
            daily=out["days"].setdefault(day,dict(pairs=0,delta_chf=0.))
            daily["pairs"]+=1;daily["delta_chf"]+=net*((test=="PASS")-(base=="PASS"))/100
            for arm,vote in (("baseline",base),("challenger",test)):
                item=by_arm[arm]
                if vote=="PASS":
                    item["net"]+=net; item["turnover"]+=capital+exit_gross
                    item["volume"][market]=item["volume"].get(market,0)+capital
                item["peak"]=max(item["peak"],item["net"])
                item["drawdown"]=max(item["drawdown"],item["peak"]-item["net"])
        if plans:result(db,now,min(r[4] for r in plans.values())-901,on_pair=pair)
    if out["priced"]:
        for arm,metric in by_arm.items():
            weights=metric["volume"]; total=sum(weights.values())
            out["arms"][arm]=dict(net_chf=metric["net"]/100,paired_drawdown_chf=metric["drawdown"]/100,
                 turnover_chf=metric["turnover"]/100,entry_volume_hhi=sum((v/total)**2 for v in weights.values()) if total else None)
        out.update(baseline_net_chf=by_arm["baseline"]["net"]/100,challenger_net_chf=by_arm["challenger"]["net"]/100,
                   matched_incremental_chf=(by_arm["challenger"]["net"]-by_arm["baseline"]["net"])/100)
    return out
