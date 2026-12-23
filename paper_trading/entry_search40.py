"""Bounded search for unexamined owner-paper markets. No order authority."""
import math
from decimal import Decimal as D
from paper_trading.entry_cost40 import FX_POLICY
from paper_trading.native_currency import FeePolicy, decimal
from paper_trading.native_valuation import charge
from paper_trading.entry_fees import entry_reserve
from paper_trading.v2_sizing import FEE, SLIPPAGE
from paper_trading.universe40 import fresh_peer

SPOT = ("kraken","gate","mexc")
REASONS = {"entry_initial_liquidation_loss","entry_forecast_below_net_cost",
           "entry_model_size_below_minimum","entry_price_deterioration",
           "entry_min_notional","entry_min_lot","entry_size"}
REFERENCE = {"kraken:USDTZUSD","kraken:ZEURZUSD"}

def number(x):
    return type(x) in (int,float) and math.isfinite(x)

def headroom(previous_ms, elapsed, positions, equity):
    try:
        decimal(equity,positive=True)
    except ValueError:
        return False
    return (number(previous_ms) and 0 < previous_ms <= 6000 and number(elapsed)
            and 0 <= elapsed < 3 and positions == [])

def comparable(row):
    return (isinstance(row,dict) and row.get("venue") in SPOT and row.get("quote") in ("USD","USDT")
            and row.get("manual_available") is True and isinstance(row.get("base"),str)
            and bool(row["base"]) and isinstance(row.get("market_key"),str)
            and row["market_key"].startswith(row["venue"]+":") and row["market_key"] not in REFERENCE)

def floor(row, size=D("10"), minimum=D(".05")):
    # Compare a common nominal amount including the rounded fee minima.
    # The screen reprices actual size, depth, FX book and lot after selection.
    spread=row.get("spread_bps")
    if not number(spread) or spread<0:return None
    fee=entry_reserve(row,settlement=row["quote"])[0][0]
    if not number(fee) or fee<0:return None
    policy=FeePolicy(max(FEE,D(str(fee))/10000),decimal(minimum),SLIPPAGE,D(".01"))
    size=decimal(size,positive=True)
    leg=charge(size,policy)/size+SLIPPAGE
    if row["quote"]=="USDT":
        fx=FX_POLICY
        leg+=charge(size,fx)/size+fx.slippage
    return spread+float(20000*leg)

def remember(queue,row,result,now):
    # Only nominal size for the cost comparison. No signal or order is copied.
    if not comparable(row) or result.get("status")!="native_no_feasible_order" or result.get("side")!="buy":
        return
    if result.get("reason") not in REASONS or row.get("search40"):return
    bar=int(now//300)*300
    if (result.get("forecast") or {}).get("source_at")!=bar:return
    key=row["market_key"]
    if key not in queue:
        sizing=(result.get("screen") or {}).get("sizing") or {}
        try:
            size=decimal(sizing.get("requested_quote","10"),positive=True)
        except ValueError:
            return
        queue[key]=(now,min(now+60,bar+300),row["base"],row["venue"],result["reason"],size)
    while len(queue)>16:queue.pop(next(iter(queue)))

def alternate(queue,catalog,now,funded,skip,last,cooldown,cash_short,minima):
    from backend.markets import market_status
    if not hasattr(catalog,"alternate_native_routes"):return None
    bar=int(now//300)*300
    for key,(seen,end,base,venue,reason,size) in list(queue.items()):
        if not bar<=seen<=now<end:
            queue.pop(key,None)
            continue
        source=catalog.lookup(key,now)
        if (not comparable(source) or source["market_key"]!=key or source["base"]!=base
                or source["venue"]!=venue or market_status(source,now) not in ("candidate","below_cost")):
            continue
        original=floor(source,size,minima.get(source["quote"],".05"))
        if original is None:continue
        choices=[]
        for row in catalog.alternate_native_routes(base,venue,now):
            if not comparable(row):continue
            peer=row["market_key"]
            if (row["base"]!=base or row["venue"]==venue or peer in skip
                    or (row["venue"],row["quote"]) not in funded
                    or last.get(peer,-1)>=bar or cooldown.get(peer,0)>now
                    or market_status(row,now) not in ("candidate","below_cost")):continue
            bid,ask,vol,at=(row.get(k) for k in ("bid","ask","quote_volume_24h","source_at"))
            estimate=floor(row,size,minima.get(row["quote"],".05"))
            if (not all(number(v) for v in (bid,ask,vol,at,estimate))
                    or not 0<bid<=ask or not 0<=now-at<90 or vol<50000
                    or row["spread_bps"]>75 or estimate>=original or cash_short(row)):continue
            choices.append((estimate,-vol,peer,row))
        if choices:
            cost,_,_,peer=min(choices,key=lambda x:x[:3])
            queue.pop(key,None)
            return dict(peer,search40=dict(kind="lower_cost_venue",origin=key,blocked=reason,
                rejected_at=seen,screened_at=now,comparison_notional=str(size),source_floor_bps=round(original,3),
                candidate_floor_bps=round(cost,3),execution_authority=False))
    return None

def extend(strategy,catalog,now,rows,funded,protected,cash_short,extra,minima=None):
    """Only substitute an unprotected revisit or append a single last evaluation."""
    last=strategy.native_last_evaluated
    cooldown=strategy.native_cooldown
    deferred=getattr(strategy,"native_below_fee",{})
    bar=int(now//300)*300
    repeated=[key for key in reversed(rows) if key not in protected and comparable(rows[key])
              and deferred.get(key)==bar and last.get(key,-1)>=bar]
    if not repeated and not extra:return rows
    skip=set(rows)|set(protected)
    peer=alternate(getattr(strategy,"route_queue40",{}),catalog,now,funded,skip,last,cooldown,cash_short,minima or {})
    if peer is None:
        from paper_trading.early42 import leader, revisit
        peer=revisit(strategy,catalog,now,funded,rows,skip,last,cooldown,cash_short)
        if peer is None:
            peer=leader(catalog,now,funded,rows,skip,last,cooldown,cash_short,minima or {})
    if peer is None:
        if repeated:
            source=rows[repeated[0]]
        else:
            # Prefer the direct USD route for extra screening. Alternate venues
            # are still considered when no USD entry slot was available.
            pool=[r for k,r in rows.items() if comparable(r) and k not in protected]
            if not pool:return rows
            source=min(pool,key=lambda r:(r["quote"]!="USD",r.get("spread_bps") or 0))
        peer=fresh_peer(catalog,now,source,funded,skip,last,cooldown,cash_short)
        if peer is None:return rows
        peer=dict(peer,search40=dict(kind="fresh_market",screened_at=now,execution_authority=False))
    if not comparable(peer) or peer["market_key"] in skip:return rows
    result=dict(rows)
    if repeated:
        removed=repeated[0]
        result.pop(removed)
        peer["search40"]["replaced"]=removed
    peer["search40"]["extra"]=not repeated
    result[peer["market_key"]]=peer
    return result
