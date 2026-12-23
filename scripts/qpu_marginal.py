"""Private, read-only financial attribution. No credentials, provider calls or promotions.

The five-minute forecast journal is not a PnL study. The 15-minute comparison
independently replays a fixed, isolated ticket with and without each provider.
No job identifiers, histograms, market names or order records leave this module.
"""
import argparse
from collections import Counter,defaultdict
from contextlib import closing
from datetime import datetime
from decimal import Decimal
import json
import math
from pathlib import Path
import sqlite3
from statistics import fmean
import time
import zlib

from backend.quantum_audit import synthetic
from backend.verdicts import readonly
from engines.quantum.physical import digest
from learning import physical_histograms as hist
from learning import paired15
from scripts import paired_archive as archive

PROVIDERS = {"IBM Quantum","IQM Resonance","Quandela Cloud","Open Quantum","Quafu clásico","Quafu-SQC"}
ALIASES = {"IBM":"IBM Quantum", "Quandela":"Quandela Cloud"}
ERRORS = (sqlite3.Error,OSError,ValueError,ArithmeticError,TypeError,KeyError,IndexError,AttributeError,zlib.error)


def provider(name):
    name = ALIASES.get(name,name)
    return name if name in PROVIDERS else "other"


def tuna(root, now):
    result = dict(scope="synthetic_only",execution_authority=False,
                  financial_reuse_confirmed=False,verified_bell=False)
    status = json.loads((root/"qi-independent-research/status.json").read_bytes())
    when = status["checked_at"]
    info = next((b for b in status.get("backends",[]) if b.get("name")=="Tuna-9"),{})
    fresh = 0 <= now-when <= 600
    enabled = bool(fresh and info.get("enabled") is True and info.get("physical") is True
                   and info.get("id")==6 and info.get("qubits")==9)
    queue = enabled and status.get("status")=="authenticated" and status.get("queue_verified") is True
    state = info.get("status")
    result.update(checked_at=when,fresh=fresh,queue_confirmed=queue,
                  backend_state=state if state in ("offline","idle","executing","calibrating","maintenance") else "unknown",
                  physical_enabled=enabled,free_financial_permission="not_verified")
    receipt = synthetic(root,now)
    if receipt and receipt==status.get("bell_receipt"):
        result.update(verified_bell=True,shots=receipt["shots"],even=receipt["even"])
    return result


def router(root, now):
    pool = json.loads((root/"quantum-free-pool-status.json").read_bytes())
    policy = json.loads((root/"quantum-policy.json").read_bytes())
    stamp = datetime.fromisoformat(pool["updated_at"])
    fresh = bool(stamp.tzinfo and 0<=now-stamp.timestamp()<=120)
    candidates = {provider(x["provider"]):dict(observer_ready=bool(fresh and x.get("ready") is True),
                   catalog_only=x.get("mode")=="catalog") for x in pool["providers"] if x["provider"] in PROVIDERS}
    with closing(readonly(root/"qpu-expansion.sqlite3")) as db:
        routes = db.execute("SELECT count(*) FROM route_controls WHERE enabled=1").fetchone()[0]
        free = db.execute("""SELECT count(*) FROM reservations WHERE route='tuna-9'
                      AND rights_research=1 AND mode='physical' AND state='completed' AND received<=?""",(now,)).fetchone()[0]
    return dict(ibm_open_configured=policy.get("ibm_open") is True,
                committee_async=policy.get("profile")=="committee_async_qpu",
                require_all=policy.get("decision_quorum")=="all_four",
                observer_current=fresh,free_observer=candidates,enabled_routes_not_grants=routes,
                tuna_physical_research_reservations_completed=free,
                account_quota_queried=False)


def campaign(root, now):
    from backend.causal_receipt import certificate
    with closing(readonly(root/"paper_v2.sqlite3")) as db:
        epoch, start = db.execute("""SELECT plan_sha,min(started) FROM native_epoch
            JOIN native_runtime_cycles ON epoch_sha=plan_sha WHERE state='operational_paper' GROUP BY plan_sha""").fetchone()
    kinds = Counter()
    n=referenced=0
    with closing(readonly(root/"qwen-final.sqlite3")) as db:
        for (raw,) in db.execute("SELECT body FROM decisions WHERE at BETWEEN ? AND ?",(start,now)):
            d=json.loads(raw)
            auth=d.get("native_authorization") or {}
            if auth.get("intent",{}).get("epoch_sha256")!=epoch:
                continue
            n+=1
            referenced+=int(bool(d.get("physical")))
            f=(d.get("evidence") or {}).get("native_forecast") or {}
            kinds[{"ridge_cpu":"classical","ridge_pqfm_cpu":"local_quantum_simulation"}.get(
                   f.get("model_method"),"other_or_no_forecast")]+=1
    found = certificate(root,start)
    verified = bool(found and found["verification"]["at"]<=now)
    return dict(started=start,native_decisions=n,forecast_classes=kinds,
                referenced_physical=referenced,verified_first_physical_veto=verified,
                physical_veto_policy="buy_only",realized_causal_pnl=None)


def forecast_metrics(samples):
    if not samples:
        return dict(n=0,delta_mae_pp=None)
    baseline = [abs(a-y) for a,b,y in samples]
    hybrid = [abs(b-y) for a,b,y in samples]
    return dict(n=len(samples),ideal_mae_pp=100*fmean(baseline),hybrid_mae_pp=100*fmean(hybrid),
                ideal_rmse_pp=100*math.sqrt(fmean(x*x for x in baseline)),
                hybrid_rmse_pp=100*math.sqrt(fmean(x*x for x in hybrid)),
                delta_mae_pp=100*(fmean(baseline)-fmean(hybrid)),
                improved=sum(x>y for x,y in zip(baseline,hybrid)))


def validate_prediction(row, features, now):
    """Bind a prospectively frozen forecast to its physical source and matured prices."""
    f = features.get(row["id"])
    if (not f or tuple(row[k] for k in ("id","provider","backend","job","symbol","available",
            "input_hash","counts","ideal","residual","shots","source")) != f):
        return False
    a,b = row["classical"], row["hybrid"]
    if not (row["policy"]==hist.GUARD and row["frozen"]==row["forecast_at"]
            and row["available"]<=row["forecast_at"]<row["entry_at"]
            and row["entry_at"]==(int(row["available"]//300)+1)*300
            and row["entry_at"]+300==row["exit_at"]<=row["known"]==row["observed"]<=now
            and row["opening"]>0 and row["closing"]>0):
        return False
    y = row["closing"]/row["opening"]-1
    return all(math.isfinite(v) for v in (a,b,y)) and all(math.isclose(x,y0,rel_tol=1e-12,abs_tol=1e-14)
        for x,y0 in ((y,row["actual"]),(abs(a-y),row["classical_error"]),(abs(b-y),row["hybrid_error"])))


def forecasts(root,now):
    valid = {}
    rejected = 0
    for r in hist.receipts(root):
        if r[4]>now or not r[3].startswith(("mexc:","kraken:","gate:")) or not r[3].endswith(("USD","USDT")):
            continue
        try:
            f = hist.features(r)
            valid[f[0]]=f
        except ERRORS:
            rejected+=1
    aggregate = {}
    groups = defaultdict(dict)
    with closing(readonly(root/hist.FILE)) as db:
        stored = set(r[0] for r in db.execute("SELECT id FROM features WHERE available<=?",(now,)))
        last = db.execute("SELECT max(at) FROM experiments WHERE at<=?",(now,)).fetchone()[0]
        for r in db.execute("""SELECT f.*,p.forecast_at,p.classical,p.hybrid,l.entry_at,l.exit_at,
                l.entry_price opening,l.exit_price closing,l.known,o.known observed,
                o.actual,o.classical_error,o.hybrid_error,g.policy,g.at frozen
              FROM features f JOIN live_predictions p USING(id) JOIN live_outcomes o USING(id)
              JOIN labels l USING(id) JOIN protected_predictions g USING(id) WHERE o.known<=?
              ORDER BY f.available,f.id""",(now,)):
            if r["id"] not in valid:
                continue
            if not validate_prediction(r,valid,now):
                rejected+=1
                continue
            key = (r["symbol"], r["entry_at"])
            value = (r["classical"],r["hybrid"],r["actual"])
            groups[provider(r["provider"])].setdefault(key,value)
            aggregate.setdefault(key,value)
    return dict(protocol="5min_ideal_collision_vs_physical_residual",label="gross_return_not_pnl",
            delta_convention="positive_reduces_error",source_verified_native_features=len(valid),
            absent_from_learning_journal=len(set(valid)-stored),rejected=rejected,last_experiment=last,
            native_distinct_windows=forecast_metrics(list(aggregate.values())),
            by_provider_overlapping={k:forecast_metrics(list(v.values())) for k,v in groups.items()})

def verified_rows(root,e):
    """Recheck each provider against the original immutable circuit and cutoff."""
    from backend.native_quantum import ibm_readout
    from engines.quantum import paper_limits
    ref=e["physical"][0]
    key,market,at,expiry=ref["input_hash"],e["market"],e["at"],ref["expires"]
    spec=None
    if (root/"belenos-live.sqlite3").exists():
        with closing(readonly(root/"belenos-live.sqlite3")) as db:
            row=db.execute("""SELECT spec FROM opportunities WHERE instrument=? AND input_hash=?
                    AND side='buy' AND created<=? AND expires=?""",(market,key,at,expiry)).fetchone()
            if row:
                spec=json.loads(row[0])
    if not spec and (root/"qpu-evidence.sqlite3").exists():
        with closing(readonly(root/"qpu-evidence.sqlite3")) as db:
            for (raw,) in db.execute("""SELECT specs FROM jobs WHERE expires=? AND status='completed'
                                AND created<=completed AND completed<=?""",(expiry,at)):
                item=json.loads(raw).get(market)
                if item and digest([market,"buy",item])==key:
                    spec=item
                    break
    if not spec or digest([market,"buy",spec])!=key or expiry!=e["bar"]+330:
        return False
    op=(key,expiry,spec)
    rows=paper_limits.readings(root,op,market,"buy",at)
    rows.extend(ibm_readout(root,market,"buy",op,at))
    if len(rows) != len(e["physical"]) or len({f["provider"] for f in e["physical"]})!=len(rows):
        return False
    return all(any(r["provider"]==f["provider"] and r["received"]==f["received"] and
                   r["input_hash"]==f["input_hash"] and r["expires"]==f["expires"] and
                   r["target_pct"]==f["limit"] for r in rows) for f in e["physical"])


def without_one(e, actual_pnl):
    """Drop one supplier from the set of ceilings, holding everything else fixed."""
    classic = e["votes"][0]
    if classic is None or e["votes"][3] is None:
        return
    for name in sorted({x["provider"] for x in e["physical"]}):
        cap = min((x["limit"] for x in e["physical"] if x["provider"]!=name),default=100)
        would_buy = classic and Decimal(e["spent"])<=Decimal(str(cap))
        without = actual_pnl[0] if would_buy else 0
        yield provider(name),would_buy!=e["votes"][3],actual_pnl[3]-without


def economy(root, now):
    start,end = now-86400,now-archive.FINALITY
    counts = Counter()
    groups = {}
    if not (root/paired15.FILE).is_file():
        return dict(status="not_installed")
    with closing(readonly(root/paired15.FILE)) as db:
        if not paired15._installed(db):
            return dict(status="awaiting_first_record")
        # Filter before decompressing any private evidence.
        rows = db.execute("""SELECT * FROM paired15 WHERE entered>=? AND entered<?
                      AND pnl IS NOT NULL AND json_type(pnl,'$[3]') IN ('integer','real')
                      ORDER BY entered,market,bar,reread""",(start,end)).fetchall()
    for row in rows:
        try:
            case = dict(row)
            case["entry"] = e = paired15.unpack(case["entry"],case["commitment"])
            case["outcome"] = paired15.unpack(case["outcome"],case["digest"])
            archive.replay(case,start,end)
            if not e["physical"] or not verified_rows(root,e):
                raise ValueError("missing_source")
        except ERRORS:
            counts["unverified"] += 1
            continue
        counts["verified"] += 1
        for name,changed,delta in without_one(e, case["outcome"]["pnl"]):
            tally = groups.setdefault(e["currency"],{}).setdefault(name,Counter())
            tally["pairs"] += 1
            tally["changed"] += int(changed)
            tally["pnl_delta_micro"] += delta
    return dict(status="observed" if groups else "awaiting_verified_pairs",counts=counts,
                by_quote_and_provider=groups,
                basis="15min shadow with provider minus without, fixed overlapping tickets, native quote before compute")


def report(root, now=None):
    root=Path(root)
    now=time.time() if now is None else now
    out=dict(observed=now,read_only=True,external_calls=0,order_authority=False,
             processing=dict(classical="ridge_cpu",simulator="ridge_pqfm_cpu_and_local_qaoa",
                 quantum_inspired="no_attributable_physical_receipt",physical="receipt_replay_only"))
    for key,fn in (("router",router),("tuna9",tuna),("campaign",campaign),
                   ("forecasts_5m",forecasts),("paired_15m",economy)):
        try:
            out[key]=fn(root,now)
        except ERRORS as err:
            out[key]=dict(status="unavailable",error_type=type(err).__name__)
    return out


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory",type=Path,default=Path("data/qunbit-v02"))
    print(json.dumps(report(parser.parse_args().directory),allow_nan=False,ensure_ascii=False,indent=2))
