"""Frozen V95 price screen and independent, paired, top-of-book size replay. Read-only."""
from collections import Counter, defaultdict
from contextlib import closing
from decimal import Decimal as D
from functools import lru_cache
import argparse
import json

from learning.hybrid_tournament_v93 import top_ok
from scripts.replay_intraday127 import readonly
from strategies.cost_edge import BUDGETS, ticket, passes, pnl, opposite
from learning.discard_followup import proceeds

# Local midnight 14 December and the last closed pre-study interval in CET.
CUT = 1797202800
END = 1797367500


def partition(at, target, recorded, cut=CUT, end=END):
    bound = cut if at < cut else end
    if not at < target <= recorded < bound:
        return None
    return "early" if at < cut else "later"


def stats(rows):
    return [dict(group=list(k), measured=len(x), wins=sum(v>0 for v in x),
                 stress_wins=sum(v>10 for v in x),mean_bps=round(sum(x)/len(x),3),
                 median_bps=round(sorted(x)[(len(x)-1)//2],3))
            for k,x in sorted(rows.items()) if x]


@lru_cache(maxsize=256)
def proxy_ticket(size, rate):
    return ticket(size,D(1),D(1),D(100),rate,{"quantity_step":".01","min_quote":0,"min_quantity":0})


def screen(db):
    # Optimistic proxy only. A close has no depth, spread, quantity step or executable fill.
    groups, counts = defaultdict(list),Counter()
    for frozen, h, predicted, raw, target, realized, observed in db.execute("""
        SELECT frozen,horizon,predicted,receipt,target,realized,observed
        FROM forecasts WHERE frozen<? ORDER BY frozen
    """,(END,)):
        counts["records"] += 1
        doc = json.loads(raw)
        if (doc.get("training_samples",0)+h//300+3 < 60 or
                doc.get("prediction_40_bars") is None or
                not doc["training_through"] <= frozen < doc["training_through"]+300
                or target != doc["training_through"]+h):
            counts["history"] += 1
            continue
        if realized is None or observed is None:
            counts["unobserved"] += 1
            continue
        fold = partition(frozen,target,observed)
        if fold is None:
            counts["purged"] += 1
            continue
        rate = max(D(".001"),D(str(doc["fee_fraction"])))
        fc = {"wide":predicted,"short":doc["prediction_40_bars"]}
        for size in BUDGETS:
            t = proxy_ticket(size,rate)
            if not t:
                continue
            cost = D(t["cost"])
            sale = proceeds(D(t["qty"])*(1+D(str(realized))),rate)
            bps = float((sale/cost-1)*10000)
            groups[fold,h,size,"baseline"].append(bps)
            if passes(t,fc,D(1),rate):
                groups[fold,h,size,"consensus"].append(bps)
            if passes(t,opposite(fc),D(1),rate):
                groups[fold,h,size,"inverse"].append(bps)
    return dict(counts=counts,returns=stats(groups))


def paired(db, groups, counts):
    for raw, out, deadline, state in db.execute("""
        SELECT snapshot,outcome,deadline,state FROM episodes WHERE at<? ORDER BY at
    """,(END,)):
        counts["episodes"] += 1
        if state != "settled":
            counts["unsettled"] += 1
            continue
        s, r = json.loads(raw),json.loads(out)
        now, finish = s["at"],r["at"]
        fold = partition(now,deadline,finish)
        q, later = s["quote"],r["quote"]
        if (not fold or not 300 <= finish-now <= 330 or not top_ok(q,now) or
                not top_ok(later,finish) or float(later["received_at"]) < deadline):
            counts["timing"] += 1
            continue
        rate = max(D(".001"),D(str(s["fee_fraction"])))
        row = dict(min_quote=s["min_notional"],min_quantity=s["min_quantity"],quantity_step=s["step"])
        returns = {}
        for n in BUDGETS:
            t = ticket(n,D(q["ask"]),D(q["bid"]),min(D(q["ask_size"]),D(q["bid_size"])),rate,row)
            if not t:
                continue
            level = (later["bid"],later["bid_size"],float(later["bid_at"]))
            profit = pnl(t,dict(rate=rate,minimum=row["min_quote"]),level,deadline,finish)
            if profit is not None:
                returns[n] = float(profit/D(t["cost"])*10000)
        if len(returns) != len(BUDGETS):
            counts["not_paired"] += 1
            continue
        counts["paired"] += 1
        for n,bps in returns.items():
            groups[fold,n,"all"].append(bps)
            groups[fold,n,s["market"].partition(":")[0]].append(bps)


def replay(directory):
    groups, counts = defaultdict(list),Counter()
    with closing(readonly(directory/"native-horizons-v95.sqlite3")) as db:
        forecasts = screen(db)
    for name in ("hybrid-learning-v93.sqlite3","hybrid-learning-usdt-v94.sqlite3"):
        with closing(readonly(directory/name)) as db:
            paired(db,groups,counts)
    return dict(price_proxy=forecasts,book_pairs=stats(groups),book_counts=counts,cut=CUT,end=END)


if __name__ == "__main__":
    from pathlib import Path
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory",type=Path)
    print(json.dumps(replay(p.parse_args().directory),sort_keys=True,allow_nan=False))
