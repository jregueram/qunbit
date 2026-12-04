"""Paper-only experiment using closed, costed observations from the preceding UTC day."""
from collections import defaultdict
from contextlib import closing
import sqlite3

from paper_trading.entry_calibration import COST_EVIDENCE

DAY=86400
NAME="prior-day-gross-vs-entry-fee-v1"


def evaluate(samples,asof):
    training=defaultdict(lambda:[0,0])
    results=[]
    for row in samples:
        at,closed,market,entry,exit_gross,fee,pnl=row
        if not (0<entry and 0<=fee and at<closed<=asof):continue
        day=int(at//DAY)
        venue=market.partition(":")[0]
        if closed<(day+1)*DAY:
            aggregate=training[day,venue]
            aggregate[0]+=exit_gross-entry
            aggregate[1]+=entry
        results.append((day,closed,venue,entry,fee,pnl))
    folds={}
    changes=[]
    for day,closed,venue,entry,fee,pnl in results:
        gross,capital=training.get((day-1,venue),(0,0))
        if not capital:continue
        # Both sides reserve a fee. The actual exit uses its own observed price and fee.
        skip=gross*entry <= 2*fee*capital
        bucket=folds.setdefault(day,dict(observations=0,skipped=0,skipped_winners=0,cash_cents=0,reference_cents=0,candidate_cents=0))
        bucket["observations"]+=1
        bucket["skipped"]+=int(skip)
        bucket["skipped_winners"]+=int(skip and pnl>0)
        bucket["reference_cents"]+=pnl
        bucket["candidate_cents"]+=0 if skip else pnl
        changes.append((closed,pnl,0 if skip else pnl))
    def worst(column):
        high=balance=drawdown=0
        # Book outcomes ending at the same instant together.
        grouped=defaultdict(int)
        for r in changes:grouped[r[0]]+=r[column]
        for _,gain in sorted(grouped.items()):
            balance+=gain
            high=max(high,balance)
            drawdown=max(drawdown,high-balance)
        return drawdown
    return dict(candidate=NAME,mode="research_only",currency="CHF",days=folds,
                complete_test_days=sum(d<int(asof//DAY) for d in folds),reference_drawdown_cents=worst(1),
                candidate_drawdown_cents=worst(2),scope="Individual costed 15-minute opportunities, without portfolio reinvestment.")


def report(directory,now):
    path=directory/"universe-strategy.sqlite3"
    if not path.is_file():return evaluate([],now)
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.25)) as db:
            rows=db.execute("""SELECT proposed,exit_at,market,json_extract(facts,'$.entry_gross_cents'),
                json_extract(exit,'$.gross_cents'),json_extract(facts,'$.reserved_entry_fee_cents'),
                json_extract(exit,'$.reserved_pnl_cents') FROM entry_probes WHERE representative=1 AND pnl IS NOT NULL
                AND exit_at<=? AND json_extract(facts,'$.cost_evidence')=?""",(now,COST_EVIDENCE))
            return evaluate([r for r in rows if all(v is not None for v in r)],now)
    except sqlite3.Error:
        return dict(candidate=NAME,mode="unavailable")


def operation_memory(directory,facts):
    """Read only earlier immutable fills of the same cash-market route."""
    path=directory/"paper_v2.sqlite3"
    route=(facts.get("evidence") or {}).get("route")
    if route not in ("core","extended") or not path.is_file():return None
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.25)) as db:
            market=facts["market"]
            if route=="extended":
                rows=db.execute("SELECT at,side,gross,fee FROM market_fills WHERE market_key=? AND at<? ORDER BY at DESC LIMIT 3",(market,facts["at"]))
            else:
                from paper_trading.v2_market import PAIRS
                asset=next((a for a,m in PAIRS.items() if "kraken:"+m==market),None)
                rows=db.execute("SELECT at,side,gross,fee FROM fills WHERE asset=? AND at<? ORDER BY at DESC LIMIT 3",(asset,facts["at"]))
            fills=[dict(at=at,side=side,gross_chf_cents=gross,fee_chf_cents=fee) for at,side,gross,fee in rows]
            instrument=asset if route=="core" else market
        closed=[]
        audit=directory/"autonomous-optimizer.sqlite3"
        if audit.is_file():
            with closing(sqlite3.connect(audit.resolve().as_uri()+"?mode=ro",uri=True,timeout=.25)) as db:
                closed=[dict(closed_at=t,net_pnl_chf=pnl) for t,pnl in db.execute(
                    "SELECT closed_at,net_pnl_chf FROM finance_episodes WHERE instrument=? AND closed_at<? ORDER BY closed_at DESC LIMIT 3",
                    (instrument,facts["at"]))]
        return dict(previous_paper_fills=fills,previous_closed_episodes=closed)
    except sqlite3.Error:
        return None
