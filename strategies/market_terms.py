"""Dated USD paper estimates independent of the conservative execution ledger."""
from decimal import Decimal as D, ROUND_CEILING
from math import isfinite

from paper_trading.v2_sizing import SLIPPAGE

FX = "dukascopy"
IEX = "alpaca_iex"
VERSION = "129.1"
UNIT = {FX: 1000, IEX: 1}
HORIZONS = (300, 900, 1800, 3600)


def up(x):
    return x.quantize(D(".01"), rounding=ROUND_CEILING)


def charges(venue, qty, buy, sell):
    """JForex self-trader and Alpaca standard NMS, one isolated round trip per day."""
    if not (qty >= UNIT[venue] and qty == int(qty) and 0 < buy and 0 < sell):
        raise ValueError("invalid_lot")
    if venue == FX:
        return up(buy * D(".000035")) + up(sell * D(".000035"))
    # CAT per executed share on both sides, SEC on sale, TAF zero per Nov 17 schedule.
    return up(2 * qty * D(".000003")) + up(sell * D(".0000206"))


def result(venue, qty, ask, bid, stress_rate, slip=SLIPPAGE):
    """Use the same observed spread, size and slippage for both comparisons."""
    from learning.discard_followup import proceeds
    from strategies.cost_edge import debit
    buy, sell = qty*ask*(1+slip), qty*bid*(1-slip)
    commission = charges(venue,qty,buy,sell)
    net = sell-buy-commission
    legacy = debit(ask*qty,stress_rate)
    conservative = proceeds(bid*qty,stress_rate)-legacy
    return dict(net=net, fees=commission, gross=(bid-ask)*qty,
                slip=(ask+bid)*qty*slip, stress=conservative,
                bps=net*10000/(qty*ask), stress_bps=conservative*10000/(qty*ask))


def rules(prices):
    """Predeclared close-only signals. No use of the next open or future prices."""
    if len(prices)<7 or any(not isfinite(p) or p <= 0 for p in prices[-7:]):
        return []
    p = prices[-7:]
    mid = sum(p[:-1])/6
    sd = (sum((x-mid)**2 for x in p[:-1])/6)**.5
    names = []
    if p[-1] > max(p[:-1]):
        names.append("channel")
    if p[-1] < mid-sd and p[-1] > p[-2]:
        names.append("recover")
    if p[-1] > p[0] and p[-2] < p[-3] and p[-1] > p[-2] and p[-1] > mid:
        names.append("resume")
    if p[-1] < p[0] and p[-1] > p[-2] > p[-3]:
        names.append("turn")
    return names


def capture(row,bars,book,entry,at):
    venue = row["venue"]
    if venue not in UNIT:
        return None
    if row["quote"]!="USD" or (venue,row["market_key"],row["base"],"USD") != (
            book.venue,book.market,book.base,book.currency):
        return None
    book.validate(at)
    if entry["at"]!=at or entry["seen"]!=book.received or entry["currency"]!="USD":
        return None
    a,b = book.asks[0],book.bids[0]
    qty = UNIT[venue]
    if not (a.at<=book.received<=at and b.at<=book.received and min(a.quantity,b.quantity)>=qty):
        return None
    if (qty<D(str(row["min_quantity"])) or qty%D(str(row["quantity_step"])) or
            qty*b.price<D(str(row["min_quote"]))):
        return None
    bar = int(at//300)*300
    end = row.get("session_end")
    if venue==IEX and not end:
        return None
    horizons = [h for h in HORIZONS if not end or at+h+30<end]
    if not horizons:
        return None
    history = bars[-7:]
    if len(history)!=7 or any(c!=bar-300*i or not c<=known<=at
                              for i,(c,_,known) in enumerate(reversed(history))):
        return None
    prices=[float(p) for _,p,_ in history]
    if not all(isfinite(x) and x>0 for x in prices):
        return None
    return dict(version=VERSION,venue=venue,market=book.market,bar=bar,horizons=horizons,
                signals=rules(prices),closes=prices,qty=qty,minimum=str(row["min_quote"]),
                price=str(a.price),size=str(a.quantity),stamp=a.at,rate=str(entry["rate"]),
                bid=str(b.price),bid_size=str(b.quantity),bid_at=b.at,seen=book.received)


def evaluate(trial,level,due,measured):
    p,q,stamp=level
    qty=trial["qty"]
    if (qty!=UNIT[trial["venue"]] or not due<=stamp<=measured<=due+30
            or not D(q)>=qty or not D(p)>0 or D(p)*qty<D(trial["minimum"])):
        return None
    return result(trial["venue"],qty,D(trial["price"]),D(p),D(trial["rate"]))
