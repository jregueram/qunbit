"""Cost-aware paper alternative. All-in budgets are independent comparisons, never orders."""
from decimal import Decimal as D, ROUND_CEILING
from math import isfinite

from learning.discard_followup import fee, proceeds
from learning.native_horizons95 import HORIZONS, estimate
from paper_trading.v2_sizing import SLIPPAGE

BUDGETS = (10, 50, 100)
HOLD = tuple(300*n for n in (1, *HORIZONS))
BUFFER = D(".001")
VERSION = "128.1"


def debit(raw, rate):
    gross = (raw*(1+SLIPPAGE)).quantize(D(".01"), rounding=ROUND_CEILING)
    return gross+fee(gross, rate)


def ticket(budget, ask, bid, capacity, rate, row):
    """Solve exact maximum lots before checking depth. Do not silently shrink a trial."""
    step = D(str(row["quantity_step"]))
    if not (0 < step and 0 < bid <= ask and 0 <= rate < 1 and capacity > 0):
        return None
    low, high = 0, int(D(budget)/(step*ask))+1
    while low+1 < high:
        n = (low+high)//2
        if debit(n*step*ask,rate) <= budget:
            low = n
        else:
            high = n
    qty = step*low
    if not 0 < qty <= capacity or qty < D(str(row["min_quantity"])) or qty*bid < D(str(row["min_quote"])):
        return None
    cost = debit(qty*ask,rate)
    drag = 1-proceeds(qty*bid,rate)/cost
    if not 0 <= drag < D(".03"):
        return None
    return dict(qty=str(qty),cost=str(cost),drag=round(float(drag)*10000,3))


def passes(t, forecast, bid, rate):
    # Both trailing estimates must clear exact two-way friction plus a 10 bp stress.
    move = min(forecast["wide"],forecast["short"])
    return (move > 0 and proceeds(D(t["qty"])*bid*(1+D(str(move))), rate)
            > D(t["cost"])*(1+BUFFER))


def forecast(bars, at):
    if len(bars) < 60 or not isfinite(at):
        return {}
    prices = []
    end = int(at//300)*300
    for i,(closed,price,known) in enumerate(reversed(bars[-142:])):
        if not (closed == end-300*i and 0 < closed <= known <= at
                and 0 < price and isfinite(price)):
            return {}
        prices.append(float(price))
    prices.reverse()
    out = {}
    for h in HOLD:
        wide, short = estimate(prices,h//300), estimate(prices[-40:],h//300)
        if all(v is not None and isfinite(v) for v in (wide,short)):
            out[str(h)] = dict(wide=wide,short=short)
    return out


def opposite(forecast):
    return {k:-v for k,v in forecast.items()}


def capture(row,bars,book,entry,at):
    """The live and replay comparators use displayed top size, not inferred deeper levels."""
    if (book.market,book.currency,book.venue,book.base) != (
            row["market_key"],row["quote"],row["venue"],row["base"]):
        return None
    if entry.get("at") != at or entry.get("seen") != book.received or entry.get("currency") != book.currency:
        return None
    b,a = book.bids[0],book.asks[0]
    if not max(int(at//300)*300,at-60) <= min(b.at,a.at,book.received) <= max(b.at,a.at,book.received) <= at:
        return None
    if book.valid_until is not None and at >= book.valid_until:
        return None
    book.validate(at)
    rate = D(entry["rate"])
    forecasts = forecast(bars,at)
    if row.get("session_end"):
        forecasts = {h:v for h,v in forecasts.items() if at+int(h)+30 < row["session_end"]}
    if not forecasts:
        return None
    tickets = {}
    for n in BUDGETS:
        t = ticket(n,a.price,b.price,min(a.quantity,b.quantity),rate,row)
        if t:
            t["signals"] = [h for h,v in forecasts.items() if passes(t,v,b.price,rate)]
            t["inverse"] = [h for h,v in forecasts.items() if passes(t,opposite(v),b.price,rate)]
            tickets[str(n)] = t
    if not tickets:
        return None
    return dict(version=VERSION,bar=int(at//300)*300,rate=str(rate),minimum=str(row["min_quote"]),
                tickets=tickets,forecasts=forecasts,ask=str(a.price),bid=str(b.price),
                ask_size=str(a.quantity),bid_size=str(b.quantity),ask_at=a.at,bid_at=b.at)


def pnl(t,setup,level,due,now):
    price, capacity, stamp = level
    price, capacity, qty = D(price), D(capacity), D(t["qty"])
    if (not due <= stamp <= min(now,due+30) or not 0 < qty <= capacity
            or not price.is_finite() or price <= 0 or price*qty < D(setup["minimum"])):
        return None
    return proceeds(price*qty,D(setup["rate"]))-D(t["cost"])
