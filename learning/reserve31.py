"""Frozen, delayed-entry diagnostics. No engines, sockets, wallets or order APIs."""
from decimal import Decimal as D, ROUND_FLOOR
from learning import paired15 as pair, flow24
from learning.selection21 import fresh, require, settle

VERSION="reserve31.1"
ARMS=("hour","distributed","momentum")
MODES={"normal":1,"stress":2}


def signal(e,now):
    order=flow24.rules(e)
    flow24.signal(e,None,now)  # calendar and full 40-bar history
    at=e["at"]
    require(e["bar"]<=at<=e["frozen_at"]<=min(now,at+10) and 0<=now-at<=40
            and all(b[2]<=at for b in e["closed_bars"]),"timing")
    q=e["quote"]
    fresh(q,at-30,at)
    require(e["initial_guard"] is True and 0<float(e["hurdle"])<.04,"guard")
    prices=[p for t,p,seen in e["closed_bars"][-13:]]
    changes=[b-a for a,b in zip(prices,prices[1:])]
    advance=prices[-1]-prices[0]
    targets={}
    if min(prices)==prices[-3] and prices[-3]<prices[-2]<prices[-1]<prices[0]:
        targets["hour"]=prices[0]
    if advance>0 and changes[-1]>0 and 2*advance>=sum(map(abs,changes)) and 2*max(changes)<=advance:
        targets["distributed"]=prices[-1]*(prices[-1]/prices[0])
    targets["momentum"]=prices[-1]*(prices[-1]/prices[-6])
    targets={k:v for k,v in targets.items() if v/prices[-1]-1>float(e["hurdle"])}
    return dict(version=VERSION,at=now,market=e["market"],bar=e["bar"],rules=order,
                close=prices[-1],targets=targets)


def enter(plan,e):
    require(plan["version"]==VERSION and plan["market"]==e["market"] and
            plan["bar"]+300==e["bar"] and e["bar"]<=e["at"]<e["bar"]+300
            and plan["at"]<e["at"]<=plan["at"]+300
            and e["at"]<=e["frozen_at"]<=e["at"]+10,"expiry")
    order=flow24.rules(e)
    require(order==plan["rules"],"terms")
    q=e["quote"]
    fresh(q,plan["at"],e["at"])
    require(min(float(q["ask_at"]),float(q["bid_at"]))>=e["bar"],"cross_bar")
    ask,bid=D(q["ask"]),D(q["bid"])
    step=D(str(order["step"]))
    qty=(D("9.70")/ask/step).to_integral_value(rounding=ROUND_FLOOR)*step
    require(ask<=bid*D("1.002") and min(D(q["bid_size"]),D(q["ask_size"]))>=2*qty>0,"liquidity")
    require(bid>D(str(plan["close"])),"confirmation")
    fills={}
    for mode,factor in MODES.items():
        try:
            paid,_=settle(order,qty,"buy",q,None,factor)
            mark,_=settle(order,qty,"sell",q,None,factor)
        except (ArithmeticError,ValueError):
            continue
        if not (0<paid<=10 and mark>paid*D(".97")):continue
        threshold=ask*(1+D("1.25")*(1-mark/paid))
        arms=sorted(k for k,v in plan["targets"].items() if D(str(v))>threshold)
        if arms:
            fills[mode]=dict(arms=arms,qty=str(qty),paid=str(paid),at=e["at"])
    return fills


def exit_net(fill,e,observed,mode):
    require(observed["parent"]==pair.pack(e)[1] and fill["at"]==e["at"],"binding")
    q=observed["quote"]
    at=observed["at"]
    require(observed==dict(pair.payoff(e,q,observed["rules"],at,observed["source"]),
                            parent=observed["parent"]),"replay")
    fresh(q,e["at"],at)
    require(all(D(str(observed["rules"][k]))==D(str(e[k]))
                for k in ("min_notional","step","min_quantity")),"lot_change")
    sold,_=settle(flow24.rules(e),D(fill["qty"]),"sell",q,None,MODES[mode])
    return str(sold-D(fill["paid"]))
