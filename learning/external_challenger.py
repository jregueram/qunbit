"""Source-balanced incremental learners and a forward-only ablation.

Features are economic numbers. Free text and author identifiers never enter the
learner. SQLite retains every accepted sample and the version that consumed it.
"""
import hashlib
import json
import math
import sqlite3
import time
from contextlib import closing
from pathlib import Path

SCHEMA_VERSION = "prior-return-v1"
SCHEMA = """
CREATE TABLE IF NOT EXISTS external_learning_samples(
    seq INTEGER PRIMARY KEY, source TEXT NOT NULL, sample TEXT NOT NULL,
    symbol TEXT NOT NULL, period REAL NOT NULL, group_id TEXT NOT NULL,
    available REAL NOT NULL, mature REAL NOT NULL, trained REAL NOT NULL, feature REAL NOT NULL,
    label REAL NOT NULL, digest TEXT NOT NULL, UNIQUE(source,sample),UNIQUE(symbol,period,group_id));
CREATE INDEX IF NOT EXISTS external_learning_window ON external_learning_samples(symbol,period,available,source);
CREATE TABLE IF NOT EXISTS external_learning_stats(
    symbol TEXT, period REAL, source TEXT, n INTEGER, sx REAL, sxx REAL, sy REAL, sxy REAL,
    sup REAL, sxup REAL, last_seq INTEGER, PRIMARY KEY(symbol,period,source));
CREATE TABLE IF NOT EXISTS external_learning_quarantine(source TEXT PRIMARY KEY, at REAL NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS external_learning_rejects(source TEXT,sample TEXT,digest TEXT,reason TEXT,at REAL,
    UNIQUE(source,sample,digest,reason));
CREATE TABLE IF NOT EXISTS external_learning_comparisons(
    trial TEXT PRIMARY KEY, symbol TEXT, evaluated REAL, expires REAL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS external_learning_recent ON external_learning_comparisons(symbol,evaluated);
"""
MIGRATIONS = (SCHEMA, """CREATE INDEX IF NOT EXISTS external_learning_window ON external_learning_samples(symbol,period,available,source);""")
ARMS = ("reference", "own", "mixed")


def _hash(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,allow_nan=False,separators=(",",":")).encode()).hexdigest()


def _open(path):
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(path,timeout=3)
    from learning.schema_migrations import migrate
    migrate(db, "external-model", MIGRATIONS)
    return db


def finite(value):
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value):
        raise ValueError("nonfinite numeric field")
    return float(value)


def text(value):
    if not isinstance(value,str) or not value.strip() or len(value)>512:
        raise ValueError("invalid identifier")
    return value


def _train(db, sample, now, own):
    src=text(sample["source"])
    sid=text(sample["sample_id"])
    symbol=text(sample["symbol"])
    source_group=text(sample["group_id"])
    if (src=="qunbit_paper") != own:
        raise ValueError("reserved source")
    if db.execute("SELECT 1 FROM external_learning_quarantine WHERE source=?", (src,)).fetchone():
        raise ValueError("source quarantined")
    a,b,p=map(finite,(sample["available_at"],sample["matured_at"],sample["period_seconds"]))
    if not 0 < p or not 0 <= a < b <= now or not math.isclose(b-a,p,abs_tol=1.e-5,rel_tol=0):
        raise ValueError("unmatured or misaligned label")
    if any(finite(sample[k]) > a for k in ("first_seen_at","features_at") if k in sample):
        raise ValueError("features not available at forecast time")
    if set(sample["features"])!={"prior_return"}:
        raise ValueError("incompatible feature schema")
    x=finite(sample["features"]["prior_return"])
    y=finite(sample["label"])
    if min(x,y)<=-1:
        raise ValueError("impossible simple return")
    # Provider-provided group labels remain provenance only. Both arms can
    # retain their observation, while the combined learner counts a window once.
    window = _hash([symbol,float(p),float(a)])
    group = ("own/" if own else "external/") + window
    ident=_hash([src,sid,symbol,p,source_group,a,b,x,y])
    prior=db.execute("SELECT digest,seq FROM external_learning_samples WHERE source=? AND sample=?", (src,sid)).fetchone()
    if prior:
        if prior[0]!=ident:
            db.execute("INSERT OR REPLACE INTO external_learning_quarantine VALUES(?,?,?)",(src,now,"historical sample edited"))
            raise ValueError("historical sample edited")
        return {"status":"duplicate","version":prior[1]}
    if db.execute("""SELECT 1 FROM external_learning_samples WHERE symbol=? AND period=? AND available=?
                    AND (source='qunbit_paper')=?""",(symbol,p,a,int(own))).fetchone():
        return {"status":"duplicate","reason":"economic_group"}
    seq=db.execute("INSERT INTO external_learning_samples(source,sample,symbol,period,group_id,available,mature,trained,feature,label,digest) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   (src,sid,symbol,p,group,a,b,now,x,y,ident)).lastrowid
    # Unitless clipped feature and bounded training response reduce outlier influence;
    # all evaluations and financial labels retain the original numeric return.
    z=max(-1.,min(1.,x/.02))
    y_fit=max(-.10,min(.10,y))
    up=float(y>0)
    db.execute("""INSERT INTO external_learning_stats VALUES(?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(symbol,period,source) DO UPDATE SET n=n+1,sx=sx+excluded.sx,
        sxx=sxx+excluded.sxx,sy=sy+excluded.sy,sxy=sxy+excluded.sxy,
        sup=sup+excluded.sup,sxup=sxup+excluded.sxup,last_seq=excluded.last_seq""",
        (symbol,p,src,1,z,z*z,y_fit,z*y_fit,up,z*up,seq))
    return {"status":"trained","version":seq}


def ingest(path, sample, *, now=None):
    """Trusted connector boundary. The caller verifies the source/trade before invoking."""
    stamp=time.time() if now is None else finite(now)
    with closing(_open(path)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        try:
            return _train(db,sample,stamp,False)
        except (ValueError,TypeError,KeyError) as exc:
            ident=hashlib.sha256(repr(sample).encode()).hexdigest()
            src=str(sample.get("source","unknown"))[:512]
            sid=str(sample.get("sample_id","unknown"))[:512]
            db.execute("INSERT OR IGNORE INTO external_learning_rejects VALUES(?,?,?,?,?)",(src,sid,ident,str(exc),stamp))
            return {"status":"rejected","reason":str(exc)}


def quarantine(path,source,reason):
    with closing(_open(path)) as db,db:
        db.execute("INSERT OR REPLACE INTO external_learning_quarantine VALUES(?,?,?)",(text(source),time.time(),text(reason)))


def _coeff(rows):
    if not rows:
        return None
    own=[r for r in rows if r[0]=="qunbit_paper"]
    outside=[r for r in rows if r[0]!="qunbit_paper"]
    # Each external source has the same total influence; together, external
    # sources have at most half the influence when own samples are available.
    weighted=[]
    for group in (own,outside):
        if group:
            weighted.extend((r,1/(len(group)*(1+bool(own and outside)))) for r in group)
    sx,sxx,sy,sxy,sup,sxup=[sum(w*r[i]/r[1] for r,w in weighted) for i in range(2,8)]
    def ridge(target,product):
        slope=(product-sx*target)/(max(0.,sxx-sx*sx)+.1)
        return [target-slope*sx,slope]
    return {"return":ridge(sy,sxy),"positive":ridge(sup,sxup),
            "samples":{r[0]:r[1] for r in rows},"last_version":max(r[8] for r in rows),
            "schema":SCHEMA_VERSION}


def snapshot(db,symbol,period,as_of=None):
    # Old receipts with legacy group strings and new receipts use the same
    # economic identity. Give the own observation priority regardless of arrival.
    as_of=time.time() if as_of is None else finite(as_of)
    rows=db.execute("""
        WITH ranked AS (
            SELECT source,seq,feature,label,ROW_NUMBER() OVER (
                PARTITION BY symbol,period,available
                ORDER BY CASE WHEN source='qunbit_paper' THEN 0 ELSE 1 END, seq
            ) AS priority
            FROM external_learning_samples s WHERE symbol=? AND period=? AND trained<=?
            AND NOT EXISTS (SELECT 1 FROM external_learning_quarantine q WHERE q.source=s.source AND q.at<=?)
        ), normalized AS (
            SELECT source,seq,max(-1.,min(1.,feature/.02)) z,max(-.1,min(.1,label)) y,
                   CAST(label>0 AS REAL) up FROM ranked WHERE priority=1
        )
        SELECT source,count(*),sum(z),sum(z*z),sum(y),sum(z*y),sum(up),sum(z*up),max(seq)
        FROM normalized GROUP BY source ORDER BY source""",(symbol,period,as_of,as_of)).fetchall()
    return {"own":_coeff([r for r in rows if r[0]=="qunbit_paper"]), "mixed":_coeff(rows)}


def predict(model,x,baseline):
    if model is None:
        return baseline, .5
    if model["schema"]!=SCHEMA_VERSION:
        raise ValueError("incompatible model preprocessing")
    z=max(-1.,min(1.,finite(x)/.02))
    def linear(m):return model[m][0]+model[m][1]*z
    return linear("return"), max(0.,min(1.,linear("positive")))

def learn_own(db, protocol, slot, reading, realized, now):
    symbol = protocol["instrument"]
    period = protocol["period_seconds"]
    key = _hash([symbol,period,slot])
    sample = dict(source="qunbit_paper",sample_id=key,group_id=key,symbol=symbol,
                  available_at=slot,matured_at=slot+period,period_seconds=period,
                  features={"prior_return":reading["prior_return"]},label=realized)
    return _train(db,sample,now,True)


def shadow(models,x,event,quote,incumbent=None):
    from paper_trading.hybrid_allocation import _live_weight
    start=time.perf_counter()
    forecasts={"reference":(x, .5 if x==0 else float(x>0))}
    for name in ("own","mixed"):
        forecasts[name]=predict(models.get(name),x,x) if models.get(name) else forecasts["reference"]
    if incumbent:
        forecasts["incumbent"]=predict(incumbent["model"],x,x)
    friction=event["fee"]+(quote["ask"]-quote["bid"])/(quote["ask"]+quote["bid"])
    targets={k:_live_weight(pair[0],event["variance"],event["risk_aversion"],0.,friction)
             for k,pair in forecasts.items()}
    return dict(prior_return=x,forecasts=forecasts,targets=targets,
                latency_ms=1000*(time.perf_counter()-start))


def evaluate(db,trial,p,now):
    from paper_trading.model_arbiter import COSTS, MIN_BLOCKS, metrics, sign_p
    if "learning_candidates" not in p or db.execute(
            "SELECT 1 FROM external_learning_comparisons WHERE trial=?",(trial,)).fetchone():
        return
    rows=db.execute("""SELECT f.slot,f.frozen,f.payload,o.received,o.payload FROM predictions f
        JOIN outcomes o ON f.trial=o.trial AND f.slot=o.slot WHERE f.trial=? AND o.received<=?
        ORDER BY f.slot""",(trial,now)).fetchall()
    if len(rows)!=len(p["blocks"]) or len(rows)<MIN_BLOCKS:
        return
    incumbent=p.get("learning_incumbent")
    names=(*ARMS,"incumbent") if incumbent else ARMS
    arms={arm:[] for arm in names}
    nets={arm:[] for arm in (*names,"ridge","hybrid","cash")}
    brier={arm:[] for arm in names}
    turnover={arm:0. for arm in names}
    def net(row):
        return row["gross_return"]-sum(row[k] for k in COSTS)
    for (slot,frozen,raw,received,endraw),(start,end) in zip(rows,p["blocks"]):
        if not (slot==start and start<=frozen<end<=received and end-start==p["period_seconds"]):
            return
        entry=json.loads(raw).get("evidence") or {}
        exit_record=json.loads(endraw)
        learning=entry.get("learning")
        results=(exit_record.get("evidence") or {}).get("learning_outcomes")
        if not learning or not results:
            return
        actual=exit_record["market_return"]
        for arm in names:
            forecast,probability=learning["forecasts"][arm]
            sample=dict(results[arm],predicted_return=forecast,latency_ms=learning["latency_ms"],market_return=actual)
            arms[arm].append(sample)
            nets[arm].append(net(sample))
            brier[arm].append((probability-float(actual>0))**2)
            turnover[arm]+=2*learning["targets"][arm]*sample["fill_ratio"]
        for arm in ("ridge","hybrid"):
            nets[arm].append(net(exit_record["candidates"][arm]))
        nets["cash"].append(0.)
    summaries={arm:dict(metrics(samples),brier=sum(brier[arm])/len(rows), turnover=turnover[arm]) for arm,samples in arms.items()}
    winners=[]
    comparisons={}
    blocked={row[0] for row in db.execute("SELECT source FROM external_learning_quarantine WHERE at<=?",(now,))}
    for arm in ("own","mixed"):
        model=p["learning_candidates"][arm]
        if model and blocked.intersection(model["samples"]):
            continue
        if not model or (arm=="mixed" and not set(model["samples"]).difference({"qunbit_paper"})):
            continue
        peers=["cash","reference","ridge","hybrid"]+(["own"] if arm=="mixed" else [])
        if incumbent:
            peers.append("incumbent")
        comparisons[arm]={other:sign_p([a-b for a,b in zip(nets[arm],nets[other])]) for other in peers}
        if (max(comparisons[arm].values())<=.05/(11 if incumbent else 9) and summaries[arm]["stressed_return"]>0
                and all(sum(nets[arm])>sum(nets[other]) for other in peers)
                and summaries[arm]["brier"]<=summaries["reference"]["brier"]):
            winners.append(arm)
    winner=max(winners,key=lambda arm:summaries[arm]["stressed_return"],default=None)
    model=p["learning_candidates"].get(winner)
    expires=p["expires_at"]
    action="promoted" if winner else "not_promoted"
    if not winner and incumbent:
        deterioration=sign_p([-x for x in nets["incumbent"]])<=.025 or sign_p(
            [x-y for x,y in zip(nets["reference"],nets["incumbent"])])<=.025
        if deterioration:
            action="rollback_to_base"
        elif incumbent["expires_at"]>now and not blocked.intersection(incumbent["model"]["samples"]):
            winner,model,expires=incumbent["winner"],incumbent["model"],incumbent["expires_at"]
            action="incumbent_retained"
    evidence=dict(winner=winner,model=model,metrics=summaries,action=action,
                  previous_version=incumbent["trial"] if incumbent else None,
                  comparisons=comparisons,trial=trial,model_revision=p["model_revision"],period_seconds=p["period_seconds"],
                  evaluated=now,expires_at=expires,windows=len(rows))
    db.execute("INSERT INTO external_learning_comparisons VALUES(?,?,?,?,?)",
               (trial,p["instrument"],now,expires,json.dumps(evidence,allow_nan=False)))


def decision(db,symbol,revision,now):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='external_learning_comparisons'").fetchone():
        return {}
    rows=db.execute("""SELECT payload FROM external_learning_comparisons WHERE symbol=? AND evaluated<=?
                       ORDER BY evaluated DESC,rowid DESC""",(symbol,now))
    for raw, in rows:
        report=json.loads(raw)
        if report["model_revision"]!=revision:
            continue
        if report["expires_at"]<=now:
            return {"winner":None,"reason":"Estudio caducado.","trial":report["trial"]}
        blocked={r[0] for r in db.execute("SELECT source FROM external_learning_quarantine WHERE at<=?",(now,))}
        if report["model"] and blocked.intersection(report["model"]["samples"]):
            return dict(report,winner=None,model=None,reason="Fuente en cuarentena.")
        return report
    return {}

def status(path, *, as_of=None):
    """Read-only server dashboard summary, including an uninitialized wallet."""
    path=Path(path)
    summary=dict(own_samples=0,external_samples=0,sources=[],rejected=0,pending_labels=0,
                 last_training=None,last_comparison=None,quarantined=[])
    if not path.is_file():
        return summary
    stamp=time.time() if as_of is None else finite(as_of)
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.25)) as db:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if {"predictions","outcomes"}<=tables:
            summary["pending_labels"]=db.execute("""SELECT count(*) FROM predictions p WHERE p.frozen<=?
                 AND NOT EXISTS (SELECT 1 FROM outcomes o WHERE p.trial=o.trial AND p.slot=o.slot AND o.received<=?)""",(stamp,stamp)).fetchone()[0]
        if "external_learning_samples" not in tables:
            return summary
        for source,n,trained in db.execute("""SELECT source,count(*),max(trained) FROM external_learning_samples
                                               WHERE trained<=? GROUP BY source ORDER BY source""",(stamp,)):
            summary["sources"].append(dict(name=source,samples=n,last_training=trained))
            summary["last_training"]=max(trained,summary["last_training"] or 0)
            summary["own_samples" if source=="qunbit_paper" else "external_samples"]+=n
        summary["rejected"]=db.execute("SELECT count(*) FROM external_learning_rejects WHERE at<=?",(stamp,)).fetchone()[0]
        summary["quarantined"]=[dict(source=s,reason=r,at=t) for s,r,t in db.execute(
            "SELECT source,reason,at FROM external_learning_quarantine WHERE at<=?",(stamp,))]
        last=db.execute("""SELECT symbol,payload FROM external_learning_comparisons WHERE evaluated<=?
                           ORDER BY evaluated DESC,rowid DESC LIMIT 1""",(stamp,)).fetchone()
        if last:
            summary["last_comparison"]=dict(json.loads(last[1]),symbol=last[0])
    return summary
