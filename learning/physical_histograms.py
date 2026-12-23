"""Read-only hardware receipt observer. Fits a classical head on physical frequency features."""
import json
import hashlib
import math
import re
import logging
import threading
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from statistics import mean

from engines.quantum.physical import digest
from engines.quantum.provider_live import job_ok, physical_backend, uuid_ok

FILE="physical-histogram-learning.sqlite3"
PERIOD=300
MODEL="qpu-collision-sgd-v1"
SCHEMA="""
CREATE TABLE IF NOT EXISTS features(
 id TEXT PRIMARY KEY,provider TEXT,backend TEXT,job TEXT,symbol TEXT,available REAL,
 input_hash TEXT,counts TEXT,ideal REAL,residual REAL,shots INTEGER,source TEXT);
CREATE TABLE IF NOT EXISTS labels(id TEXT PRIMARY KEY, entry_at REAL,exit_at REAL,known REAL,
 entry_price REAL,exit_price REAL,source TEXT);
CREATE TABLE IF NOT EXISTS experiments(version TEXT PRIMARY KEY,at REAL,payload TEXT);
CREATE TABLE IF NOT EXISTS live_predictions(id TEXT PRIMARY KEY,forecast_at REAL,version TEXT,
 classical REAL,hybrid REAL,train_n INTEGER);
CREATE TABLE IF NOT EXISTS protected_predictions(id TEXT PRIMARY KEY,policy TEXT,at REAL,
 selected TEXT,forecast REAL,evidence_days INTEGER);
CREATE TABLE IF NOT EXISTS protected_gate(policy TEXT PRIMARY KEY, decided REAL, selected TEXT, details TEXT);
CREATE TABLE IF NOT EXISTS live_outcomes(id TEXT PRIMARY KEY,known REAL,actual REAL,classical_error REAL,hybrid_error REAL);
"""


def dump(x):
    return json.dumps(x,separators=(",",":"),sort_keys=True,allow_nan=False)


def readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=.25)


def receipts(directory):
    from learning.expansion_study import measurements
    for rec,_ in measurements(directory):
        yield rec
    path=directory/"qpu-evidence.sqlite3"
    if path.exists():
        with closing(readonly(path)) as db:
            for key,job,backend,created,received,expires,raw,observations in db.execute(
                """SELECT input_hash,job_id,backend,created,completed,expires,specs,counts FROM jobs
                   WHERE status='completed' AND counts IS NOT NULL AND completed BETWEEN created AND expires"""):
                specs=json.loads(raw)
                if not str(backend).startswith("ibm_") or "simulator" in backend.lower() or not re.fullmatch(r"[a-z0-9]{20,32}",str(job)) or digest(specs)!=key:
                    continue
                observations=json.loads(observations)
                for symbol,spec in specs.items():
                    if symbol.startswith("__") or symbol not in observations:
                        continue
                    yield "IBM",backend,job,symbol,received,key,spec,observations[symbol],path.name
    path=directory/"belenos-live.sqlite3"
    if not path.exists():
        return
    with closing(readonly(path)) as db:
        tables={x[0] for x in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table,submit,multi in (("results","submissions",False),("provider_results","provider_submissions",True)):
            if not {table,submit,"opportunities"}<=tables:
                continue
            provider_column="r.provider" if multi else "'Quandela'"
            constraint=" AND r.provider=s.provider AND r.backend=s.backend" if multi else ""
            for provider,backend,job,symbol,side,received,key,spec,counts in db.execute(f"""
                SELECT {provider_column},r.backend,r.job_id,r.instrument,r.side,r.received,r.input_hash,o.spec,r.counts
                FROM {table} r JOIN {submit} s ON r.input_hash=s.input_hash AND r.job_id=s.job_id {constraint}
                JOIN opportunities o ON o.input_hash=r.input_hash AND o.instrument=r.instrument
                  AND o.side=r.side AND o.expires=r.expires
                WHERE s.state='completed' AND s.started>=o.created AND r.received BETWEEN s.started AND r.expires"""):
                spec=json.loads(spec)
                genuine=(job_ok(provider,job) and physical_backend(provider,backend)) if multi else (
                    backend=="qpu:belenos" and uuid_ok(job))
                if genuine and digest([symbol,side,spec])==key:
                    yield provider,backend,job,symbol,received,key,spec,json.loads(counts),path.name


def features(receipt):
    provider,backend,job,symbol,at,key,spec,counts,source=receipt
    expected=list(spec["probabilities"])
    dimension=len(expected)
    if dimension not in (4,8) or len(spec["energies"])!=dimension:
        raise ValueError("unsupported circuit dimension")
    if any(not math.isfinite(v) or not 0<=v<=1 for v in expected) or abs(sum(expected)-1)>1.e-5:
        raise ValueError("invalid ideal distribution")
    if not isinstance(counts,dict) or not counts or any(not isinstance(k,str) or len(k)!=int(math.log2(dimension))
            or set(k)-{"0","1"} or type(v) is not int or v<0 for k,v in counts.items()):
        raise ValueError("invalid physical histogram")
    if datetime.fromisoformat(spec["last_close_utc"]).timestamp()>at:
        raise ValueError("circuit uses future candle")
    shots=sum(counts.values())
    if shots<2:
        raise ValueError("insufficient shots")
    ideal=sum(p*p for p in expected)
    collision=sum(n*(n-1) for n in counts.values())/(shots*(shots-1))
    identifier=hashlib.sha256(dump([provider,backend,job,symbol,key]).encode()).hexdigest()
    return identifier,provider,backend,job,symbol,at,key,dump(counts),ideal,collision-ideal,shots,source


def label(directory,symbol,at,now):
    entry=(math.floor(at/PERIOD)+1)*PERIOD
    exit_at=entry+PERIOD
    if exit_at>now:
        return None
    local=symbol in {"BTC","ETH","EUR","USD"}
    file="paper_v2.sqlite3" if local else "universe-strategy.sqlite3"
    if not (directory/file).exists():
        return None
    with closing(readonly(directory/file)) as db:
        query=("""
          SELECT closed_at,known_at,price,source FROM strategy_bars WHERE asset=? AND closed_at IN (?,?)
          AND source LIKE 'Kraken%OHLC%'"""
          if local else "SELECT close_at,known,close_price,market FROM bars WHERE market=? AND close_at IN (?,?)")
        bars=db.execute(query+" ORDER BY 1",(symbol,entry,exit_at)).fetchall()
    if len(bars)!=2 or bars[0][3]!=bars[1][3]:
        return None
    for closed,known,price,_ in bars:
        if not (closed<=known<=now and float(price)>0 and math.isfinite(float(price))):
            return None
    return (entry,exit_at,max(b[1] for b in bars),float(bars[0][2]),float(bars[1][2]),file+":"+bars[0][3])


def fit(rows):
    # Freeze all predictions at receipt availability. Outcomes enter the update
    # queue separately and only when their exit observation was actually known.
    events=[]
    for row in rows:
        ident,provider,symbol,at,ideal,residual,entry,exit_at,known,opening,closing=row
        events.append((at,0,ident,row))
        if known is not None:
            events.append((known,1,ident,row))
    weights={"classical":[0.,0.],"hybrid":[0.,0.,0.]}
    pending={}
    errors={arm:[] for arm in weights}
    by_provider={}
    used=set()
    n=0
    predictions=[]
    for _,kind,ident,row in sorted(events,key=lambda e:(e[0],e[1],e[3][3],e[2])):
        _,provider,symbol,at,ideal,residual,entry,exit_at,known,opening,closing=row
        vectors={"classical":[1.,ideal],"hybrid":[1.,ideal,residual]}
        if kind==0:
            preds={arm:sum(x*w for x,w in zip(vectors[arm],weights[arm])) for arm in weights}
            pending[ident]=(preds,n)
            continue
        preds,seen=pending.pop(ident)
        group=(symbol,entry,exit_at)
        # Multiple providers can measure the same opportunity. One independent
        # financial window gets one update, selected by earliest known receipt.
        if group in used:
            continue
        used.add(group)
        actual=closing/opening-1
        by_provider[provider]=by_provider.get(provider,0)+1
        for arm,w in weights.items():
            errors[arm].append(abs(preds[arm]-actual))
            # Bounded label/gradient is for training only. Errors use the raw return.
            target=max(-.1,min(.1,actual))
            forecast=sum(x*coef for x,coef in zip(vectors[arm],w))
            for j,x in enumerate(vectors[arm]):
                w[j]+=.35/math.sqrt(n+1)*((target-forecast)*x-.001*w[j])
        predictions.append(dict(id=ident,trained_before=seen,known_at=known,
                                market_return=actual,predictions=preds))
        n+=1
    for item in predictions:
        item["abs_error_difference"]=abs(item["predictions"]["hybrid"]-item["market_return"])-abs(item["predictions"]["classical"]-item["market_return"])
    days=len({int(item["known_at"]//86400) for item in predictions})
    return dict(model=MODEL, independent_utc_days=days,weights=weights,trained_samples=n,by_provider=by_provider,
                comparison_basis="reconstrucción cronológica con disponibilidad documentada; objetivo de precio bruto a cinco minutos",
                metrics={arm:{"mae":mean(e) if e else None} for arm,e in errors.items()},
                predictions=predictions,promoted=False)

# Fixed before the first eligible prospective outcome. There is one scheduled
# look; historical reconstruction and prior policy generations are ineligible.
GUARD = "physical-receipts-mae-20-utc-days-v1"
HOLDOUT_DAYS = 20


def shot_precision(shots,residual):
    """Distribution-free 95% McDiarmid radius for empirical collision probability.

    Under independent shots, replacing one measured bitstring changes at most
    n-1 of n(n-1)/2 matching pairs, hence bounded difference 2/n. This covers
    sampling noise only, not calibration drift or correlated hardware errors.
    """
    radius=min(1.,math.sqrt(2*math.log(40)/shots))
    return radius,abs(residual)>radius


def protected_gate(db,as_of,*,record=True):
    existing=db.execute("SELECT decided,details FROM protected_gate WHERE policy=?",(GUARD,)).fetchone()
    if existing and existing[0]<=as_of:
        return json.loads(existing[1])
    daily={}
    seen=set()
    # Group concurrent providers observing the same financial window and then
    # aggregate across instruments per UTC day. Only fully ended days count.
    for symbol,entry,exit_,c,h in db.execute("""
        SELECT f.symbol,l.entry_at,l.exit_at,o.classical_error,o.hybrid_error
        FROM protected_predictions g JOIN live_predictions p USING(id) JOIN live_outcomes o USING(id)
        JOIN labels l USING(id) JOIN features f USING(id)
        WHERE g.policy=? AND g.at<l.entry_at AND p.forecast_at<l.entry_at AND o.known<?
        ORDER BY l.exit_at,f.symbol,f.available,f.id""",(GUARD,as_of)):
        window=(symbol,entry,exit_)
        day=int(exit_//86400)
        if window in seen or (day+1)*86400>as_of:
            continue
        seen.add(window)
        daily.setdefault(day,[]).append(c-h)
    differences=[mean(daily[d]) for d in sorted(daily)[:HOLDOUT_DAYS]]
    n=len(differences)
    wins=sum(d>0 for d in differences)
    p_value=sum(math.comb(n,k) for k in range(wins,n+1))/2**n if n else None
    selected="classical"
    enough=n==HOLDOUT_DAYS
    if enough and p_value<=.025 and mean(differences)>0:
        selected="hybrid"
    report=dict(policy=GUARD,selected=selected,days=n,required_days=HOLDOUT_DAYS,wins=wins,
                test="one fixed prospective look; paired UTC-day sign test",
                p_value=p_value if enough else None,mean_daily_mae_reduction=mean(differences) if n else None,
                scope="forecast research only",decided_at=as_of if enough else None)
    if enough and not existing and record:
        db.execute("INSERT INTO protected_gate VALUES(?,?,?,?)",(GUARD,as_of,selected,dump(report)))
    return report


def run(directory, *, output=None, now=None):
    directory=Path(directory)
    dest=Path(output) if output else directory/FILE
    now=time.time() if now is None else float(now)
    rejected={}
    with closing(sqlite3.connect(dest,timeout=2)) as db,db:
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        for receipt in receipts(directory):
            if receipt[4]>now:
                continue
            try:
                vector=features(receipt)
            except (TypeError,KeyError,ValueError,OverflowError) as exc:
                reason=str(exc)
                rejected[reason]=rejected.get(reason,0)+1
                continue
            db.execute("INSERT OR IGNORE INTO features VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",vector)
        for key,symbol,available in db.execute("""SELECT f.id,f.symbol,f.available FROM features f
                LEFT JOIN labels l ON l.id=f.id WHERE l.id IS NULL AND f.available<=?""",(now,)).fetchall():
            answer=label(directory,symbol,available,now)
            if answer is not None:
                db.execute("INSERT INTO labels VALUES(?,?,?,?,?,?,?)",(key,*answer))
        rows=db.execute("""SELECT f.id,f.provider,f.symbol,f.available,f.ideal,f.residual,
                l.entry_at,l.exit_at,l.known,l.entry_price,l.exit_price FROM features f
                LEFT JOIN labels l ON l.id=f.id AND l.known<=? WHERE f.available<=? ORDER BY f.id""",(now,now)).fetchall()
        identity=hashlib.sha256(dump([MODEL,GUARD,rows]).encode()).hexdigest()
        # Finalize genuine live scores even if all training inputs are unchanged.
        db.execute("""INSERT OR IGNORE INTO live_outcomes
            SELECT p.id,l.known,l.exit_price/l.entry_price-1,abs(p.classical-(l.exit_price/l.entry_price-1)),
                   abs(p.hybrid-(l.exit_price/l.entry_price-1)) FROM live_predictions p JOIN labels l USING(id)
            WHERE p.forecast_at<l.entry_at AND l.known<=?""",(now,))
        gate=protected_gate(db,now)
        existing=db.execute("SELECT payload FROM experiments WHERE version=?",(identity,)).fetchone()
        if existing:
            return dict(json.loads(existing[0]),protected_gate=gate)
        report=fit(rows)
        report["protected_gate"]=gate
        precisions=[shot_precision(n,r) for n,r in db.execute("SELECT shots,residual FROM features WHERE available<=?",(now,))]
        report["shot_precision"]=dict(assumption="independent shots; excludes device drift",
            mean_95_bound=mean(x[0] for x in precisions) if precisions else None,
            outside_95_bound=sum(x[1] for x in precisions),receipts=len(precisions))
        report["protected_historical_mae"]=report["metrics"]["classical"]["mae"]
        report["protected_historical_basis"]="Classical shadow baseline; historical data never qualify the hybrid."

        trained_version=hashlib.sha256(dump([MODEL,report["weights"],report["predictions"]]).encode()).hexdigest()
        previous=db.execute("SELECT payload FROM experiments ORDER BY at DESC LIMIT 1").fetchone()
        previous=json.loads(previous[0]) if previous else {}
        trained_at=previous.get("last_training_at") if previous.get("model_version")==trained_version else now
        report.update(model_version=trained_version,last_training_at=trained_at if report["trained_samples"] else None,
                      pending=sum(r[8] is None for r in rows),receipts=len(rows),rejected=rejected,
                      status="entrenado en sombra" if report["trained_samples"] else "pendiente de etiquetas")
        for ident,_,_,available,ideal,residual,entry,*_ in rows:
            planned=(math.floor(available/PERIOD)+1)*PERIOD
            frozen_at=max(time.time(),now)
            if entry is None and available<=frozen_at<planned:
                classic,hybrid=report["weights"]["classical"],report["weights"]["hybrid"]
                inserted=db.execute("INSERT OR IGNORE INTO live_predictions VALUES(?,?,?,?,?,?)",
                    (ident,frozen_at,trained_version,classic[0]+classic[1]*ideal,
                     hybrid[0]+hybrid[1]*ideal+hybrid[2]*residual,report["trained_samples"])).rowcount
                if inserted:
                    pred=hybrid[0]+hybrid[1]*ideal+hybrid[2]*residual if gate["selected"]=="hybrid" else classic[0]+classic[1]*ideal
                    db.execute("INSERT INTO protected_predictions VALUES(?,?,?,?,?,?)",
                               (ident,GUARD,frozen_at,gate["selected"],pred,gate["days"]))
        db.execute("INSERT INTO experiments VALUES(?,?,?)",(identity,now,dump(report)))
        return report


def status(directory):
    path=Path(directory)/FILE
    if path.exists():
        with closing(readonly(path)) as db:
            row=db.execute("SELECT payload FROM experiments ORDER BY at DESC LIMIT 1").fetchone()
            live=db.execute("SELECT count(*),avg(classical_error),avg(hybrid_error) FROM live_outcomes").fetchone()
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            guarded=None
            if "protected_predictions" in tables:
                guarded=protected_gate(db,time.time(),record=False)
            pending=db.execute("SELECT count(*) FROM live_predictions").fetchone()[0]-live[0]
        if row:
            report={k:v for k,v in json.loads(row[0]).items() if k not in ("weights","predictions")}
            if guarded:
                report["protected_gate"]=guarded
            return dict(report,
                        prospective=dict(mature=live[0],pending=pending,classical_mae=live[1],hybrid_mae=live[2]))
    return dict(status="pendiente de recibos",trained_samples=0,by_provider={},pending=0,last_training_at=None,
                metrics={},model_version=None,comparison_basis=None,promoted=False)

_guard=threading.Lock()
_retry_at={}
_running=set()


def schedule(directory):
    """Offer research work without waiting for SQLite on the financial engine thread."""
    directory=Path(directory)
    with _guard:
        now=time.monotonic()
        if directory in _running or now<_retry_at.get(directory,0):
            return
        _running.add(directory)
        _retry_at[directory]=now+30
    def execute():
        try:
            run(directory)
        except (sqlite3.Error,OSError,ValueError,TypeError,KeyError) as exc:
            logging.getLogger(__name__).warning("No se pudo actualizar el estudio de histogramas: %s",type(exc).__name__)
        finally:
            with _guard:
                _running.discard(directory)
    threading.Thread(target=execute,name="qunbit-histogram-learning",daemon=True).start()
