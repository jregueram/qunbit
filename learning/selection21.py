"""Prospective cross-sectional research. Pure calculations, no order interface."""
from decimal import Decimal as D, ROUND_FLOOR
from statistics import fmean, pstdev
import math

from learning import paired15
from paper_trading.native_currency import FeePolicy, decimal
from paper_trading.native_valuation import amounts, check_lot

VERSION="selection21.1"
NAMES=("classic","continuation","rebound","cash")
KEYS=tuple(f"{mode}/{arm}" for mode in ("normal","stress") for arm in NAMES)
INITIAL="92.23"
FX="kraken:USDTZUSD"


def require(ok,why):
    if not ok:raise ValueError(why)


def candidates(e,now):
    require(isinstance(e.get("base"),str) and e["base"],"base")
    base=e["base"].upper()
    require(e["market"].split(":")[0] in ("kraken","gate","mexc") and base not in ("CHF","EUR","USD","USDT")
            and e["currency"] in ("USD","USDT") and e["version"]==paired15.VERSION,"market")
    bars=e["closed_bars"]
    require(len(bars)==40 and bars[-1][0]==e["bar"]==int(now//300)*300
            and all(b[0]-a[0]==300 for a,b in zip(bars,bars[1:]))
            and all(t<=seen<=e["at"] and math.isfinite(p) and p>0 for t,p,seen in bars)
            and e["bar"]<=e["at"]<=e["frozen_at"]<=now and e["frozen_at"]-e["at"]<=10,"history")
    x=e["quote"]
    require(paired15.top_ok(x,now) and max(float(x[k]) for k in ("bid_at","ask_at"))<=float(x["received_at"])<=e["at"],"stale")
    qty=decimal(e["quantity"],positive=True)
    require(e["initial_guard"] is True and type(e["votes"][0]) is bool,"guard")
    p=[b[1] for b in bars]
    classic=e["votes"][0]
    mom=p[-1]/p[-6]-1
    result={}
    if classic:result["classic"]=(mom-float(e["hurdle"]),mom)
    if D(x["ask"])>D(x["bid"])*D("1.002") or min(D(x["ask_size"]),D(x["bid_size"]))<3*qty:
        return result
    r=[b/a-1 for a,b in zip(p,p[1:])]
    if (classic and fmean(p[-6:])>fmean(p[-24:]) and p[-1]>p[-13]
        and sum(i>0 for i in r[-6:])>=4 and abs(D(str(p[-1]))-D(str(p[-2])))<=D(str(p[-2]))*D('.01')):
        result["continuation"]=((p[-1]/p[-13]-1)/max(.0001,pstdev(r[-30:])),mom)
    mid=fmean(p[-22:-2])
    width=pstdev(p[-22:-2])
    if width>0 and p[-2]<=mid-2*width and p[-3]>p[-2] and p[-2]<p[-1]<mid:
        room=mid/p[-1]-1
        result["rebound"]=(room,room)
    return result


def select(entries,now):
    picks={};count=invalid=0
    for e,parent in entries:
        try:
            scores=candidates(e,now)
        except (TypeError,ValueError,ArithmeticError,KeyError,IndexError,AttributeError):
            invalid+=1
            continue
        count+=1
        for name,(score,room) in scores.items():
            old=picks.get(name)
            if old and (-old["score"],old["entry"]["market"])<=(-score,e["market"]):continue
            picks[name]=dict(score=score,room=room,entry=e,parent=parent)
    return dict(valid=count,excluded=invalid,picks=picks)


def wallet():
    return dict(cash=INITIAL,nav=INITIAL,peak=INITIAL,position=None,closed=0,wins=0,paused=False,
                missed=0,drawdown="0",realized="0")


def fresh(q,after,now):
    received=float(q["received_at"])
    times=[float(q[k]) for k in ("bid_at","ask_at")]
    require(after<min(times)<=max(times)<=received<=now and now-min(times)<30
            and paired15.top_ok(q,now),"unpriced")


def currency(side,value,fx,multiple):
    if fx is None:return value
    buy=side=="buy"
    require(D(fx["ask"])-D(fx["bid"])<=(D(fx["ask"])+D(fx["bid"]))*D(".0025"),"fx_spread")
    require(value<=D(fx["ask_size" if buy else "bid_size"]),"fx_depth")
    policy=FeePolicy(D(".002")*multiple,D(".05")*multiple,D(".0005")*multiple,D(".01"))
    _,gross,fee=amounts(side,value*D(fx["ask" if buy else "bid"]),policy)
    return gross+fee if buy else gross-fee


def settle(order,qty,side,q,fx,multiple):
    check_lot(qty,order["step"],order["min_quantity"])
    leg="ask" if side=="buy" else "bid"
    require(qty<=D(q[leg+"_size"]),"depth")
    policy=FeePolicy(*(decimal(order[k],positive=True)*multiple for k in ("fee_fraction","minimum_fee","slippage")),D(".01"))
    _,gross,fee=amounts(side,qty*D(q[leg]),policy,min_notional=order["min_notional"])
    native=gross+fee if side=="buy" else gross-fee
    return currency(side,native,fx,multiple),fee


def evaluate(w,key,pick,books,cut,now):
    """Only acts on a post-decision quote. Missing marks never free inventory."""
    pos=w["position"]
    mode,arm=key.split("/")
    multiple=2 if mode=="stress" else 1
    if not pos and (w["paused"] or not pick or arm=="cash"):return dict(action="wait",reason="flat")
    order=pos["rules"] if pos else pick["entry"]
    market=order["market"]
    cash=D(w["cash"])
    if pos:w["nav"]=None
    def read(symbol):
        record=books.get(symbol)
        require(record is not None,"unpriced")
        q=record["quote"]
        fresh(q,cut,now)
        return q
    try:
        q=read(market)
        fx=read(FX) if order["currency"]=="USDT" else None
        if fx is not None:require((books[FX]["base"],books[FX]["currency"])==("USDT","USD"),"fx_identity")
        require(books[market]["base"]==order["base"] and books[market]["currency"]==order["currency"],"identity")
        require(all(D(str(books[market]["rules"][k]))==D(str(order[k])) for k in
                    ("step","min_quantity","min_notional")),"lot_change")
        if pos:
            qty=D(pos["qty"])
            proceeds,fee=settle(order,qty,"sell",q,fx,multiple)
            paid=D(pos["paid"])
            nav=cash+proceeds
            peak=max(D(w["peak"]),nav)
            dd=1-nav/peak
            w.update(nav=str(nav),peak=str(peak),drawdown=str(max(D(w["drawdown"]),dd)),
                     paused=w["paused"] or dd>=D(".02"))
            if pos.get("exit"):
                require(pos["exit_at"]<=cut and now>pos["exit_at"],"no_requote")
                net=proceeds-paid
                w.update(position=None,cash=str(nav),closed=w["closed"]+1,wins=w["wins"]+int(net>0),
                         realized=str(D(w["realized"])+net))
                return dict(action="sell",market=market,qty=str(qty),value=str(proceeds),net=str(net),
                            reason=pos["exit"],trigger=pos["exit_at"],parent=pos["signal"],fee_quote=str(fee))
            reason=("protection" if w["paused"] or proceeds<=paid*D(".97") else
                    "target" if proceeds>=paid*D("1.01") else "time" if now>=pos["expires"] else None)
            if reason:pos.update(exit=reason,exit_at=now)
            return dict(action="trigger" if reason else "hold",market=market,reason=reason,mark=str(proceeds))
        require(150<=cut-order["bar"]<270 and 0<=now-cut<60 and now<order["bar"]+300,"expired")
        budget=min(D("15"),cash*D(".15"))
        step=decimal(order["step"],positive=True)
        # Conservative allowance for cent rounding, minimums, slippage and conversion.
        denom=D(q["ask"])*(D(fx["ask"]) if fx else D(1))
        qty=((budget*D(".95")/denom)/step).to_integral_value(rounding=ROUND_FLOOR)*step
        paid,fee=settle(order,qty,"buy",q,fx,multiple)
        mark,_=settle(order,qty,"sell",q,fx,multiple)
        nav=cash-paid+mark
        dd=1-nav/D(w["peak"])
        require(paid<=budget and mark>paid*D(".97") and dd<D(".02"),"cost_or_limit")
        if arm!="classic":
            require(min(D(q["ask_size"]),D(q["bid_size"]))>=3*qty and D(q["ask"])<=D(q["bid"])*D("1.002"),"liquidity")
            remaining=(1+D(str(pick["room"])))*D(str(order["closed_bars"][-1][1]))/D(q["bid"])-1
            require(remaining>D("1.25")*(1-mark/paid),"depleted")
        rules={k:order[k] for k in ("market","base","currency","step","min_quantity","min_notional",
                                     "fee_fraction","minimum_fee","slippage")}
        signal=paired15.pack([VERSION,key,cut,pick["parent"]])[1]
        w.update(cash=str(cash-paid),nav=str(nav),drawdown=str(max(D(w["drawdown"]),dd)),
                 position=dict(rules=rules,paid=str(paid),qty=str(qty),signal=signal,opened=now,expires=now+900))
        return dict(action="buy",market=market,qty=str(qty),value=str(paid),signal=signal,fee_quote=str(fee))
    except (ValueError,KeyError,TypeError,ArithmeticError) as exc:
        w["missed"]+=1
        return dict(action="wait",market=market,reason=str(exc) if isinstance(exc,ValueError) else type(exc).__name__)
