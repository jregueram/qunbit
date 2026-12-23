"""Read-only, as-of replay of *declined* opportunities. Run as scripts.replay_intraday127."""
import argparse
from collections import Counter
from contextlib import closing
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3

from learning import intraday_report as scores
from strategies.intraday import ARMS, STEP, VERSION, WINDOW, evaluate


def readonly(path):
    uri = path.resolve(strict=True).as_uri()+"?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=3)


def reconstruct(db, market, at, entry):
    # The archive has dated closes, not the pre-decision order book or the exit capacity at entry.
    # Do not backfill pressure or assume that a same-instant full sale was possible.
    if not entry.get("cost") or not entry.get("quantity") or entry.get("error"):
        return {"version":VERSION, "skip":"entry"}
    if not (0 <= at-entry["seen"] <= 60 and entry["seen"] >= int(at//STEP)*STEP):
        return {"version":VERSION, "skip":"stale_entry"}
    prices = db.execute("""
        SELECT close_at,close_price,known FROM bars WHERE market=? AND close_at<=? AND known<=?
        AND close_at>? ORDER BY close_at DESC LIMIT ?
    """,(market,at,at,at-STEP*WINDOW,WINDOW)).fetchall()
    return evaluate(prices[::-1], at) or {"version":VERSION, "skip":"bars"}


def single_slot(samples, now):
    """100 quote units per arm and venue. Reserve the full debit until its recorded exit.
    Unmeasured exits freeze that lane instead of assuming flat P&L or recycling the principal.
    """
    lanes, seen = {}, set()
    for market,at,entry,state,measured,received,qty,profit in sorted(samples, key=lambda x:x[1]):
        trial = entry["intraday"]
        if trial.get("skip") or at > now:
            continue
        key = (market,trial["bar"])
        if key in seen:
            continue
        seen.add(key)
        for arm in ("all", *ARMS):
            if arm != "all" and arm not in trial["signals"]:
                continue
            group = (market.partition(":")[0],entry["currency"],arm)
            lane = lanes.setdefault(group, dict(cash=D(100), peak=D(100), drawdown=D(0), trades=0,
                                                busy=0, insufficient=0, until=0, frozen=False))
            if lane["frozen"] or at <= lane["until"]:
                lane["busy"] += 1
                continue
            if not 0 < D(entry["cost"]) <= lane["cash"]:
                lane["insufficient"] += 1
                continue
            status, _ = scores.result(entry,at,state,measured,received,qty,profit,now)
            if status != "measured":
                lane["cash"] -= D(entry["cost"])
                lane["frozen"] = True
                continue
            lane["until"] = measured
            lane["trades"] += 1
            lane["cash"] += D(profit)
            lane["peak"] = max(lane["peak"],lane["cash"])
            lane["drawdown"] = max(lane["drawdown"],lane["peak"]-lane["cash"])
    return [dict(venue=v, currency=c, arm=a, settled_net=None if r["frozen"] else str(r["cash"]-100),
                 max_closed_drawdown=str(r["drawdown"]), completed=r["trades"], busy=r["busy"],
                 insufficient=r["insufficient"], frozen=r["frozen"]) for (v,c,a),r in lanes.items()]


def attribution(samples, now):
    """Mean basis points on the same entry debit. Spread and book impact remain in gross."""
    seen, groups = set(), {}
    for market,at,entry,*observed in sorted(samples, key=lambda x:x[1]):
        trial = entry["intraday"]
        if trial.get("skip") or at > now:
            continue
        key = (market,trial["bar"])
        if key in seen:
            continue
        seen.add(key)
        status, net = scores.result(entry,at,*observed,now)
        if status != "measured" or not entry.get("exit_vwap"):
            continue
        bought = sum(D(l["price"])*D(l["quantity"]) for l in entry["levels"])
        sold = D(entry["exit_vwap"])*D(entry["quantity"])
        gross = (sold-bought)*10000/D(entry["cost"])
        for arm in ("all", *trial["signals"]):
            g = groups.setdefault(arm, Counter())
            g["n"] += 1
            g["gross"] += gross
            g["net"] += net
            g["before_cost_wins"] += int(gross > D("1e-12"))
            g["wins"] += int(net > 0)
    return {arm:dict(n=g["n"],gross_positive=g["before_cost_wins"],net_positive=g["wins"],
                     gross_bps=round(float(g["gross"]/g["n"]),3),
                     net_bps=round(float(g["net"]/g["n"]),3),
                     cost_bps=round(float((g["gross"]-g["net"])/g["n"]),3))
            for arm,g in groups.items()}


def period(probes, bars, epoch, start, end):
    # Purge the full 30s grace period at each partition. No label crosses the cutoff.
    samples, raw = [], Counter()
    for market,at,entry,*observed in scores.records(probes,epoch,start,end-STEP-30, with_vwap=True):
        raw[market.partition(":")[0]] += 1
        entry["intraday"] = reconstruct(bars,market,at,entry)
        samples.append((market,at,entry,*observed))
    return dict(since=start,until=end,source_counts=raw, attribution=attribution(samples,end),
                portfolios=single_slot(samples,end),
                **scores.summarize(samples,end))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory",type=Path)
    parser.add_argument("--epoch",required=True)
    for name in ("start","split","end"):
        parser.add_argument("--"+name,required=True,type=int)
    args = parser.parse_args()
    if not (args.start+330 < args.split < args.end-330 and
            not any(x%STEP for x in (args.start,args.split,args.end))):
        parser.error("Choose disjoint intervals on UTC 5 min boundaries")
    with closing(readonly(args.directory/"discard-followup.sqlite3")) as probes, \
            closing(readonly(args.directory/"universe-strategy.sqlite3")) as bars:
        print(json.dumps(dict(pre=period(probes,bars,args.epoch,args.start,args.split),
                              holdout=period(probes,bars,args.epoch,args.split,args.end)),
                         sort_keys=True,allow_nan=False))


if __name__ == "__main__":
    main()
