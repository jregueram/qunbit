"""Cross-sectional intraday paper challenge. Freeze one selection from 2024 only."""
import gzip
import json
from collections import defaultdict, deque
from statistics import median

from scripts.replay_markets129 import sessions, stats, trade

UNIVERSE=("AAPL","AMZN","INTC","MSFT","NVDA","QQQ","SLV","SPY")


def signals(metrics):
    # All observations through the end of the 10:00 New York bar. No future membership.
    eligible=[m for m,x in metrics.items() if x["close"]<=400 and abs(x["gap"])<.1]
    spy=metrics.get("SPY")
    if len(eligible)<2 or not spy:
        return {}
    out={}
    def pick(label,field,predicate):
        pool=[m for m in eligible if predicate(metrics[m])]
        if pool:
            out[label]=max(pool,key=lambda m:(metrics[m][field],m))
    pick("leader","move",lambda x:x["move"]>0 and spy["move"]>0)
    pick("relative","move",lambda x:x["move"]>0>spy["move"])
    pick("volume_break","rv",lambda x:x["rv"]>=1.5 and x["close"]>x["high"])
    pick("gap_up","rv",lambda x:x["gap"]>=.01 and x["move"]>0)
    pick("gap_recovery","rv",lambda x:x["gap"]<=-.01 and x["move"]>0)
    pick("flush","rv",lambda x:x["move"]<-.01 and x["bounce"]>0)
    pick("pullback","rv",lambda x:x["move"]>0 and x["bounce"]<0 and spy["move"]>0)
    return out


def evaluate(folders):
    books=defaultdict(dict)
    for folder in folders:
        for symbol in UNIVERSE:
            rows=json.loads(gzip.decompress((folder/(symbol+".json.gz")).read_bytes()))
            for day,bars in sessions(rows).items():
                if symbol in books[day]:
                    raise ValueError("duplicate session")
                books[day][symbol]=bars
    history=defaultdict(lambda:deque(maxlen=20))
    previous={}
    arms=defaultdict(list)
    for day,all_bars in sorted(books.items()):
        todays={}
        for symbol,bars in all_bars.items():
            first=[bars.get(i) for i in range(570,605,5)]
            if not all(first):
                continue
            vol=sum(b["v"] for b in first)
            past=history[symbol]
            if symbol in previous and len(past)==20:
                op=first[0]["o"]
                c=first[-1]["c"]
                todays[symbol]=dict(close=c,move=c/op-1,gap=op/previous[symbol]-1,
                    rv=vol/median(past),high=max(b["h"] for b in first[:-1]),
                    bounce=c/first[-2]["c"]-1)
            past.append(vol)
        for label,sym in signals(todays).items():
            # Submit at 10:10 with fixed size, once per date per hypothetical account.
            for hold,exit_time in (("60",670),("close",950)):
                bars=all_bars[sym]
                value=trade(bars,610,exit_time)
                if 610 in bars and bars[610]["o"]*1.001>400:
                    value=None
                arms[day[:4],label+"_"+hold].append((day,sym,value))
        previous={s:v[955]["c"] for s,v in all_bars.items() if 955 in v}
    years={y:{k:stats(v) for (a,k),v in arms.items() if a==y}
           for y in ("2024","2025","2026")}
    eligible=[(v["daily"],name) for name,v in years["2024"].items()
              if v["n"]>=50 and v["n"]>=.9*v["cases"] and v["without_best"]>0
              and v["profit_factor"] and v["profit_factor"]>1]
    return dict(years=years,chosen=max(eligible)[1] if eligible else None)


if __name__=="__main__":
    from pathlib import Path
    import sys
    print(json.dumps(evaluate([Path(v) for v in sys.argv[1:]]),allow_nan=False))
