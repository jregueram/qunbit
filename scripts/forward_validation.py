"""Chronological evaluation of frozen forecasts. Estimates in quote units never become USD fills."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from statistics import fmean, pstdev

from learning.quote_forecast138 import project, VERSION
from paper_trading.model_arbiter import COSTS
from paper_trading.native_valuation_study import outcomes
from scripts.forward_coverage import collect, read

METHODS=("flat","ridge","hybrid","anchor")
STEP=300
BLOCK=3600


def _features(db, record):
    p=record["prediction"]
    slot, frozen=record["start"],record["frozen"]
    symbol=record["instrument"]
    entry=p["evidence"]
    q=entry["quote"]
    if not (p["trained_through"]<=slot<=frozen<=slot+60 and
            all(slot<=q[k]<=frozen for k in ("bid_at","ask_at","observed_at"))):
        raise ValueError("Noncausal inputs")
    # Fixed 1-hour regime from visible bars only. Never use the outcome or later corrections.
    bars=db.execute("""SELECT close_at,close_price FROM bars
        WHERE market=? AND close_at<=? AND known<=? ORDER BY close_at DESC LIMIT 13""",
        (symbol,slot,frozen)).fetchall()
    regime="insufficient"
    if (len(bars)==13 and all(t==slot-i*STEP and price>0 for i,(t,price) in enumerate(bars))
            and bars[0][1]==entry["native_close"]):
        r=bars[0][1]/bars[-1][1]-1
        regime="up" if r>.005 else "down" if r<-.005 else "range"
    prices=project(entry["native_close"],q["bid"],q["ask"],p["candidates"]["hybrid"]["predicted_return"])
    prediction=dict(flat=0.,ridge=p["candidates"]["ridge"]["predicted_return"],
                    hybrid=prices["base"],anchor=prices["anchor"])
    venue, instrument=symbol.split(":",1)
    now=datetime.fromtimestamp(slot, timezone.utc)
    liquidity=min(q["bid_size"]*q["bid"],q["ask_size"]*q["ask"])/entry["equity_quote"]
    midpoint=(q["ask"]+q["bid"])/2
    spread=(q["ask"]-q["bid"])/midpoint
    return dict(trial=record["trial"],instrument=symbol,venue=venue,quote=entry["reference"],
                regime=regime, day=now.date().isoformat(), hour=f"{now.hour:02d}", block=int(slot//BLOCK),
                start=slot,trained_through=p["trained_through"],frozen=frozen,observed=q["observed_at"],
                depth="below_budget" if liquidity<1 else "1_to_10x" if liquidity<10 else "over_10x",
                spread=spread, close=entry["native_close"], midpoint=midpoint,
                forecasts=prediction, remaining={k:(v-prices["midpoint"])/(1+prices["midpoint"])
                                                 for k,v in prediction.items()})


def _score(record):
    end=record["end"]
    out=record["outcome"]
    exit_info=out["evidence"]
    entry=record["prediction"]["evidence"]
    q=exit_info["quote"]
    if not (record["start"]+STEP==end<=exit_info["received_at"]<=record["received"]<=end+60
            and all(end<=q[k]<=record["received"] for k in ("bid_at","ask_at","observed_at"))
            and math.isclose(exit_info["native_close"]/entry["native_close"]-1,out["market_return"],abs_tol=1e-10)):
        raise ValueError("Unaligned close")
    detail={}
    terms=outcomes(entry,q,exit_info["fee_one_way"],exit_cost=exit_info.get("native_cost"),detail=detail)
    return dict(realized=out["market_return"],received=record["received"],
                limitations=detail["limitations"], usd_measured=detail["allow_usd_promotion"],
                estimates=terms, original=out["candidates"])


def _metrics(rows, method):
    errors=[r["forecasts"][method]-r["realized"] for r in rows]
    def sign(z):
        return (z>0)-(z<0)
    return dict(n=len(rows),mae_bp=round(1e4*fmean(map(abs,errors)),6),
                bias_bp=round(1e4*fmean(errors),6),rmse_bp=round(1e4*math.sqrt(fmean(e*e for e in errors)),6),
                direction=sum(sign(r["forecasts"][method])==sign(r["realized"]) for r in rows)/len(rows),
                active_predictions=sum(r["forecasts"][method]!=0 for r in rows))


def _groups(rows, field):
    values=defaultdict(list)
    for r in rows:
        values[r[field]].append(r)
    return {str(key):{m:_metrics(items,m) for m in METHODS} for key,items in sorted(values.items())}


def _economics(rows):
    """Independent quote sleeves, not a compounded path. No weights invented for the anchor."""
    data={}
    for cur in sorted({r["quote"] for r in rows}):
        group=[r for r in rows if r["quote"]==cur]
        for method in ("ridge","hybrid"):
            measured=[r["estimates"][method] for r in group if r["estimates"] is not None]
            if not measured:
                continue
            net=[x["gross_return"]-sum(x[c] for c in COSTS) for x in measured]
            stressed=[v-x["commission"]-x["spread"]-x["slippage"] for x,v in zip(measured,net)]
            data.setdefault(cur,{})[method]=dict(observed=len(group),quoted=len(measured),
                incomplete=len(group)-len(measured),usd_eligible=sum(r["usd_measured"] for r in group),
                filled=sum(x["fill_ratio"]>0 for x in measured),positive=sum(x>0 for x in net),
                mean_bp=1e4*fmean(net), stressed_mean_bp=1e4*fmean(stressed),
                worst_bp=1e4*min(net),best_bp=1e4*max(net),
                tail_5pct_bp=1e4*fmean(sorted(net)[:math.ceil(len(net)*.05)]),
                mean_costs_bp={k:1e4*fmean(x[k] for x in measured) for k in COSTS})
    return data


def progressive(rows):
    """Hourly test folds and a full 5-minute embargo; ties enter the lower bin."""
    rows=sorted(rows,key=lambda r:(r["start"],r["instrument"]))
    groups=defaultdict(list)
    for row in rows:
        groups[row["block"]].append(row)
    folds=[]
    for block, current in sorted(groups.items()):
        start=block*BLOCK
        train=[x for x in rows if x["received"]<=start-STEP]
        values=sorted(x["forecasts"]["hybrid"] for x in train)
        thresholds=[values[math.ceil(i*len(values)/10)-1] for i in range(1,10)] if len(train)>=20 else []
        for x in current:
            x["decile"]=str(1+sum(x["forecasts"]["hybrid"]>q for q in thresholds)) if thresholds else "insufficient"
        folds.append(dict(starts=start,ends=start+BLOCK,training=len(train),
                          last_label_received=max((x["received"] for x in train),default=None),
                          test=len(current),thresholds=thresholds))
    return folds


def evaluate(root,cut,prefix):
    with closing(read(root,"forward-model-native-v94.sqlite3")) as db, closing(read(root,"universe-strategy.sqlite3")) as market:
        summary, observations=collect(db,cut,prefix)
        rows=[dict(_features(market,x),**_score(x)) for x in observations]
    if not rows:
        raise ValueError("No matured observations")
    folds=progressive(rows)
    groups={field:_groups(rows,field) for field in ("venue","instrument","hour","quote","day","depth","regime","decile","block")}
    variability={}
    for method in METHODS:
        variability[method]={}
        for cluster in ("day","start"):
            values=[group[method]["mae_bp"] for group in _groups(rows,cluster).values()]
            variability[method][cluster]=dict(independent_clusters_not_assumed=len(values),
                min_cluster_mae_bp=min(values),max_cluster_mae_bp=max(values),
                sd_cluster_mae_bp=pstdev(values))
    return dict(cutoff_utc=cut,revision=summary["revision"],anchor=VERSION,
                historical=True,promotion=False,valid_until=cut,holdout_after=cut,
                coverage=summary["by_revision"][summary["revision"]],
                uncertainty=variability,diagnostics={m:_metrics(rows,m) for m in METHODS},
                by_group=groups,hourly_folds=folds,quote_scenarios_only=_economics(rows),
                limitations=dict(Counter(reason for r in rows for reason in r["limitations"])),
                rows=rows)


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--cut",type=Path,required=True)
    cli.add_argument("--at",type=float,required=True)
    cli.add_argument("--revision",required=True)
    cli.add_argument("--out",type=Path,required=True)
    a=cli.parse_args()
    report=evaluate(a.cut,a.at,a.revision)
    a.out.write_text(json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False),encoding="utf8")
    print(report["diagnostics"],report["limitations"])
