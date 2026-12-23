"""Read-only replay of Qunbit FX books and cached raw IEX 5-minute bars."""
import gzip
import json
import sqlite3
from collections import defaultdict
from datetime import datetime
from decimal import Decimal as D
from math import isfinite
from statistics import mean, median
from zoneinfo import ZoneInfo
from strategies.market_terms import result, rules, FX, IEX

SPLIT = '2026-09-01'
NY = ZoneInfo("America/New_York")
FX_SPLIT = 1797370200  # 22:30 CET on 15 Dec.
FX_END = 1797371100
FX_START = 1797369143
HALF_SPREAD = D(".0001")


def sessions(rows):
    by_day=defaultdict(dict)
    previous=None
    for row in rows:
        t=datetime.fromisoformat(row["t"]).astimezone(NY)
        if previous is not None and t<=previous:
            raise ValueError("Nonmonotone bars")
        previous=t
        minute=t.hour*60+t.minute
        if not (570<=minute<960) or minute%5 or t.second or t.microsecond:
            continue
        if not all(isfinite(row[k]) and row[k]>0 for k in ("c","o","v","n","l","h")):
            continue
        if not row["l"]<=min(row["o"],row["c"])<=max(row["o"],row["c"])<=row["h"]:
            continue
        by_day[t.date().isoformat()][minute]=row
    return by_day


def trade(day,start,end):
    # First eligible bar open after one full 5-minute delay. A stop uses
    # a close, then the same latency, never the high or low of a bar.
    if start not in day:
        return None
    ask=D(str(day[start]["o"]))*(1+HALF_SPREAD)
    for t in range(start,end-5,5):
        if t not in day:
            return None
        mark=D(str(day[t]["c"]))*(1-HALF_SPREAD)
        z=result(IEX,1,ask,mark,D(".001"))
        if z["net"]>=10 or z["bps"]<=-300:
            end=t+10
            break
    if end not in day:
        return None
    bid=D(str(day[end]["o"]))*(1-HALF_SPREAD)
    return result(IEX,1,ask,bid,D(".001"))


def equity_cases(day):
    # One independent hypothetical share per rule/asset/day. No compounding.
    seen=set()
    for t in range(600,881,5):
        if not all(k in day for k in range(t-30,t+1,5)):
            continue
        closes=[day[k]["c"] for k in range(t-30,t+1,5)]
        choices=rules(closes)
        if t==600:
            choices.append("open")
            if closes[-1]>day[570]["o"]:
                choices.append("opening_strength")
            elif closes[-1]<day[570]["o"]:
                choices.append("opening_weakness")
        for rule in choices:
            if rule in seen:
                continue
            seen.add(rule)
            for horizon,end in (("60",t+70),("close",950)):
                yield rule+"_"+horizon, trade(day,t+10,end)

def stats(rows):
    observed=[(date,sym,v) for date,sym,v in rows if v is not None]
    stat=dict(cases=len(rows),n=len(observed))
    if not observed:
        return stat
    bps=[float(v['bps']) for _,_,v in observed]
    gross=[float(v['net']) for _,_,v in observed]
    daily=defaultdict(list)
    for (date,_,v),bp in zip(observed,bps):
        daily[date].append(bp)
    by_day=[mean(x) for x in daily.values()]
    losses=-sum(x for x in gross if x<0)
    return dict(stat,days=len(by_day),wins=sum(x>0 for x in bps),
                mean=round(mean(bps),3),median=round(median(bps),3),
                stress=round(mean(float(v['stress_bps']) for _,_,v in observed),3),
                profit_factor=round(sum(x for x in gross if x>0)/losses,3) if losses else None,
                daily=round(mean(by_day),3),
                without_best=round(mean(sorted(by_day)[:-1]),3) if len(by_day)>1 else None)


def equities(folder):
    groups=defaultdict(list)
    counts={}
    for path in sorted(folder.glob('*.json.gz')):
        rows=json.loads(gzip.decompress(path.read_bytes()))
        sym=path.name.partition('.')[0]
        days=sessions(rows)
        counts[sym]=[len(rows),len(days)]
        for date,day in days.items():
            fold="early" if date<SPLIT else "late"
            for name,v in equity_cases(day):
                groups[fold,name].append((date,sym,v))
    scores={f:{name:stats(v) for (a,name),v in groups.items() if f==a} for f in ("early","late")}
    eligible=[(v["daily"],name) for name,v in scores["early"].items()
              if v["n"]>=100 and v["days"]>=50 and v["n"]>=.9*v["cases"]]
    pick=max(eligible)[1] if eligible else None
    return dict(files=counts,selected_by_early_only=pick,results=scores)


def fx(db,end):
    groups=defaultdict(list)
    seen=set()
    for market,t,state,measured,entry,raw in db.execute("""
        SELECT market,decided,state,measured,entry,outcome FROM probes
        WHERE market LIKE 'dukascopy:%' AND decided>=? AND decided<?
        AND json_type(entry,'$.cost128')='object' ORDER BY decided,cycle
    """,(FX_START,end)):
        bound=FX_SPLIT if t<FX_SPLIT else end
        if t+330>=bound:
            continue
        data=json.loads(entry)
        setup=data["cost128"]
        k=market,setup["bar"]
        if k in seen or min(D(setup["ask_size"]),D(setup["bid_size"]))<1000:
            continue
        seen.add(k)
        obs=json.loads(raw or '{}')
        value=None
        if state=='measured' and obs.get("bids") and t+300<=obs["received"]<=measured<=t+330:
            price,size,stamp=obs["bids"][0]
            if D(size)>=1000 and t+300<=stamp<=measured:
                value=result(FX,1000,D(setup["ask"]),D(price),D(setup["rate"]))
        forecast=setup['forecasts'].get("300")
        arms=["all"]
        if forecast and min(forecast.values())>0:
            arms.append("positive")
        if forecast and max(forecast.values())<0:
            arms.append("negative")
        move=(data.get("intraday") or {}).get("move_bps")
        if move:
            arms.append("trend" if move>0 else "reversal")
        for arm in arms:
            groups[("early" if t<FX_SPLIT else "late")+"_"+arm].append((int(t//86400),market,value))
    return {name:stats(v) for name,v in groups.items()}


if __name__=="__main__":
    from pathlib import Path
    from contextlib import closing
    import argparse
    import time
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--iex",type=Path)
    p.add_argument("--fx",type=Path)
    args=p.parse_args()
    report={}
    if args.iex:
        report["equities"]=equities(args.iex)
    if args.fx:
        end=min(FX_END,int(time.time()))
        with closing(sqlite3.connect(args.fx.resolve(strict=True).as_uri()+"?mode=ro",uri=True)) as db:
            report.update(fx=fx(db,end),fx_end=end)
    print(json.dumps(report,sort_keys=True,allow_nan=False))
