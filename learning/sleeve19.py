"""One funded position per virtual USD sleeve. No API for order submission."""
from decimal import Decimal as D, ROUND_FLOOR
from hashlib import sha256
import json
from paper_trading.native_currency import FeePolicy
from paper_trading.native_valuation import amounts, check_lot
from learning import variants19 as signals

BTC="XXBTZUSD"
SYMBOLS=(BTC,"XETHZUSD","SOLUSD","XXRPZUSD")
ARMS=signals.NAMES+("cash","passive","momentum")
VERSION="sleeve19.1"
POLICIES=[FeePolicy(D(".008")*i,D(".05")*i,D(".0005")*i,D(".01")) for i in (1,2)]


def encode(x):
    return json.dumps(x,sort_keys=True,separators=(",",":"),allow_nan=False)


def digest(x):
    return sha256(encode(x).encode()).hexdigest()


def new():
    return dict(cash="100.00",peak="100.00",equity="100.00",position=None,paused=False,closed=0)


def decide(samples, at):
    hist={}
    decisions={}
    for k,v in samples.items():
        candles=v["ohlcv"]
        if not candles:continue
        bars=[(x[0],x[4],v["known"]) for x in candles]
        sig=signals.signals(bars,candles,as_of=at)
        if not sig["trend"]["valid"] or candles[-1][0]!=int(at//300)*300:
            continue
        hist[k]=bars
        mom=bars[-1][1]/bars[-6][1]-1
        for key,buy,leave,hold in (("cash",False,False,0),("passive",k==BTC,False,10**8),
                ("momentum",mom>.018,mom<=0,3)):
            sig[key]=dict(valid=True,buy=buy,exit=leave,max_bars=hold,score=mom,reason=key)
        decisions[k]=sig
    ranks={k:signals.rotation(hist,held=k,as_of=at) for k in [None,*hist]}
    return decisions,ranks


def settlement(book,qty,side,policy):
    check_lot(qty,book["step"],book["minimum"])
    buy=side=="buy"
    px=D(book["ask" if buy else "bid"])
    if qty>D(book["ask_size" if buy else "bid_size"]):
        raise ValueError("depth")
    _,gross,fee=amounts(side,qty*px,policy,min_notional=book["min_quote"])
    return (gross+fee if buy else gross-fee),fee


def good(book,start,end):
    if not book:return False
    try:
        return (start<min(book["bid_at"],book["ask_at"])
                and max(book["bid_at"],book["ask_at"])<=book["received"]<=end
                and end-min(book["bid_at"],book["ask_at"])<=60
                and 0<D(book["bid"])<=D(book["ask"])
                and min(D(book[k]) for k in ("bid_size","ask_size","step","minimum","min_quote"))>0)
    except (KeyError,TypeError,ArithmeticError,ValueError):
        return False


def tick(wallet,name,decisions,ranks,books,start,end,stress=False,cap=15):
    # Decisions are fixed before reading the next executable quote. No reranking
    # on fills, and no same-event reuse of sale proceeds.
    policy=POLICIES[int(stress)]
    cash=D(wallet["cash"])
    pos=wallet["position"]
    event=dict(action="wait",reason="no_signal")
    if pos:
        k=pos["market"]
        sig=decisions.get(k,{}).get(name,{})
    else:
        if wallet["paused"] or name=="cash" or (name=="passive" and wallet["closed"]):
            return dict(action="wait",reason="cash")
        eligible=[k for k,v in decisions.items() if v[name]["valid"] and v[name]["buy"]
                  and (name!="rotation" or ranks.get(None)==k)]
        if not eligible:
            return event
        k=min(eligible,key=lambda x:(-decisions[x][name]["score"],x))
        sig=decisions[k][name]
    event.update(market=k,signal_id=digest([VERSION,signals.VERSION,name,k,start,sig,stress,cap]))
    book=books.get(k)
    if pos:wallet["equity"]=None
    if not good(book,start,end):
        return dict(event,reason="unpriced")
    try:
        if pos:
            qty=D(pos["qty"])
            mark,charge=settlement(book,qty,"sell",policy)
            paid=D(pos["paid"])
            nav=cash+mark
            peak=max(D(wallet["peak"]),nav)
            wallet.update(peak=str(peak),equity=str(nav),paused=wallet["paused"] or nav<=peak*D(".98"))
            reason=None
            if mark<=D(".97")*paid or wallet["paused"]:reason="protection"
            elif end>=pos["expires"]:reason="time"
            elif sig.get("valid") and (sig["exit"] or (name=="rotation" and ranks.get(k)!=k)):
                reason="invalidation"
            elif pos.get("stop") and float(book["bid"])<=pos["stop"]:reason="trailing"
            if not reason:
                if sig.get("stop"):pos["stop"]=max(pos.get("stop") or 0,sig["stop"])
                return dict(event,reason="hold")
            wallet.update(position=None,cash=str(nav),closed=wallet["closed"]+1)
            return dict(event,action="sell",reason=reason,qty=str(qty),value=str(mark),
                        fee=str(charge),net=str(mark-paid),opened=pos["at"],parent=pos["signal_id"])
        if int(start//300)!=int(end//300):
            return dict(event,reason="expired")
        budget=min(cash*D(".15"),D(cap))
        step=D(book["step"])
        qty=((budget-max(policy.minimum,budget*policy.fraction)-D(".02"))/
             (D(book["ask"])*(1+policy.slippage))/step).to_integral_value(rounding=ROUND_FLOOR)*step
        paid,charge=settlement(book,qty,"buy",policy)
        mark,_=settlement(book,qty,"sell",policy)
        if paid>budget or mark<=paid*D(".97") or cash-paid+mark<=D(wallet["peak"])*D(".98"):
            return dict(event,reason="cost_or_limit")
        if sig.get("target") and qty*D(str(sig["target"]))*(1-policy.slippage)*(1-policy.fraction)<=paid:
            return dict(event,reason="range_cost")
        wallet.update(cash=str(cash-paid),equity=str(cash-paid+mark),
             position=dict(market=k,qty=str(qty),paid=str(paid),at=end,signal_id=event["signal_id"],
                           stop=sig.get("stop"),expires=end+300*sig["max_bars"]))
        return dict(event,action="buy",reason=sig["reason"],value=str(paid),qty=str(qty),fee=str(charge))
    except (ValueError,ArithmeticError,KeyError,TypeError):
        return dict(event,reason="lot_or_depth")
