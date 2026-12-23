"""Owner-only USD portfolio chart. The ledger determines exposure, never the shape of a line."""
from collections import Counter
from datetime import datetime
from decimal import Decimal as D
import json
import math


def classify(item):
    status=item.get("status")
    reason=item.get("reason")
    if status=="native_rehearsal_fill":
        return "orders"
    if status in ("native_market_unavailable","native_catalog_unavailable","native_catalog_stale",
                  "native_signal_expired","native_bars_stale","native_forecast_wait","native_forecast_missing",
                  "native_exit_reference_unavailable","native_news_veto"):
        return "data"
    if status=="native_hold" and reason not in ("asset_budget_143","asset_target_met_across_venues"):
        return "hold"
    if reason in ("entry_direction_not_confirmed","entry_no_direction_agreement"):
        return "other"
    if status in ("native_no_feasible_order","native_forecast_cost_veto","native_depth_or_risk_veto",
                  "native_loss_limit","native_no_capital","native_hold","native_residual_below_minimum"):
        return "cost"
    return "other"


def activity(db,epoch,rows,cache):
    # Store aggregate counts only, for the last 500 completed valuations. Only
    # newly closed cycles need a second JSON decode after the chart warms up.
    current={row[5] for row in rows}
    missing=sorted(current-cache.keys())
    if missing:
        placeholders=",".join("?"*len(missing))
        for ident,body in db.execute(f"""SELECT id,body FROM native_runtime_cycles WHERE
            id IN ({placeholders}) AND epoch_sha=? AND finished IS NOT NULL""",(*missing,epoch)):
            results=json.loads(body).get("results") or []
            cache[ident]=Counter(classify(a) for a in results if isinstance(a,dict))
    counts=Counter()
    for ident in current:
        counts.update(cache[ident])
    return counts,{ident:cache[ident] for ident in current}


def exposure(rows,receipts,counts):
    # The caller checked that this wallet opened with no inventory. Include
    # orders before the first observation so an existing holding is not lost.
    if len(rows)<2:
        return None
    times=[datetime.fromisoformat(at).timestamp() if at else finished for finished,_,at,*rest in reversed(rows)]
    if any(not math.isfinite(t) for t in times) or any(a>=b for a,b in zip(times,times[1:])):
        return None
    start,end=times[0],times[-1]
    holdings={}
    spans=[]
    entered=None
    buys=sells=0
    for row in sorted(receipts,key=lambda x:x["at"]):
        order=row["fill"]
        t=row["at"]
        if t>end:break
        k=order["market"]
        buy=order["side"]=="buy"
        if start<=t<=end:
            if buy:buys+=1
            else:sells+=1
        if buy and not holdings:
            entered=max(t,start)
        amount=holdings.get(k,D(0))+D(order["quantity"])*(1 if buy else -1)
        if amount<0:return None
        if amount:
            holdings[k]=amount
        else:
            holdings.pop(k,None)
        if not holdings and entered is not None:
            if t>entered:spans.append([entered,t])
            entered=None
    if entered is not None and entered<end:
        spans.append([entered,end])
    invested=sum(b-a for a,b in spans)
    return dict(start=start,end=end,invested_s=round(invested,3),
                flat_pct=round(100*(1-invested/(end-start)),2),buys=buys,sells=sells,
                spans=spans,gaps=sum(b-a>60 for a,b in zip(times,times[1:])),
                evaluations=sum(counts.values()),reasons={k:counts.get(k,0) for k in
                ("hold","cost","data","other","orders")})

