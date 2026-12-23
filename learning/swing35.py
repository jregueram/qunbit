"""Causal USD four-hour analogue forecasts and single-position shadow portfolios."""
from decimal import Decimal as D, ROUND_FLOOR
from math import isfinite, sqrt
from statistics import fmean
from learning import selection21 as sim, paired15
from learning.selection21 import require

VERSION="H35.1"
STEP=14400
MARKETS={"XBT":("BTC","kraken:XXBTZUSD"),"ETH":("ETH","kraken:XETHZUSD"),
         "SOL":("SOL","kraken:SOLUSD"),"XRP":("XRP","kraken:XXRPZUSD"),
         "ADA":("ADA","kraken:ADAUSD"),"LTC":("LTC","kraken:XLTCZUSD")}
HOURS=(4,12,24,72)
FLOOR=.02125
ARMS=tuple(f"{kind}{h}" for kind in ("analog","confirm") for h in HOURS[1:])+("momentum","passive","cash")
KEYS=tuple(m+"/"+k for m in ("normal","stress") for k in ARMS)

def sigma(xs):
    m=sum(xs)/len(xs)
    return sqrt(sum((v-m)**2 for v in xs)/len(xs))

def features(prices):
    require(len(prices)>=475 and all(type(p) in (float,int) and isfinite(p) and p>0 for p in prices),"prices")
    r=[0.]+[v/u-1 for u,v in zip(prices,prices[1:])]
    x=[None]*24
    for i in range(24,len(prices)):
        s=max(.0001,sigma(r[i-23:i+1]))
        x.append((r[i]/s,(prices[i]/prices[i-6]-1)/(s*sqrt(6)),
                (prices[i]/fmean(prices[i-23:i+1])-1)/(s*sqrt(24)),sigma(r[i-5:i+1])/s))
    return x

def forecast(p,x,i):
    require(474<=i<len(p) and len(p)==len(x),"warmup")
    a,b,c,d=x[i]
    dist={j:(e-a)**2+(f-b)**2+(g-c)**2+(k-d)**2
          for j,(e,f,g,k) in enumerate(x[i-450:i-1],i-450)}
    by={}
    for h in HOURS:
        n=h//4
        # Last eligible target ends one full bar before this signal.
        pool=range(i-432-n,i-n)
        nearest=sorted(pool,key=dist.__getitem__)[:48]
        future=lambda j:p[j+n]/p[j]-1
        y=sorted(future(j) for j in nearest)
        by[str(h)]=dict(mean=sum(min(.12,max(-.12,v)) for v in y)/60,
            prob=sum(v>FLOOR for v in y)/48,base=sum(future(j)>FLOOR for j in pool)/432,
            q20=y[9],latest_label=max(nearest)+n-i)
    return dict(predictions=by,close=p[i],momentum=p[i]/p[i-6]-1,up=p[i]>p[i-1])

def shortlist(series):
    choices={}
    for symbol,r in sorted(series.items()):
        m=MARKETS[symbol][1]
        def add(arm,edge,h):
            old=choices.get(arm)
            if not old or (-edge,m)<(-old["edge"],old["market"]):
                choices[arm]=dict(market=m,symbol=symbol,close=r["close"],edge=edge,hours=h)
        if symbol=="XBT":add("passive",0.,None)
        if r["momentum"]>FLOOR:add("momentum",r["momentum"],24)
        for h in HOURS[1:]:
            f=r["predictions"][str(h)]
            if f["mean"]<=FLOOR or f["prob"]<=.5:continue
            add("analog"+str(h),f["mean"],h)
            if r["momentum"]>0 and r["up"] and f["q20"]>-.03:
                add("confirm"+str(h),f["mean"],h)
    return choices

def wallet():
    return dict(cash="100.00",peak="100.00",nav="100.00",position=None,closed=0,wins=0,
                realized="0",fees="0",drawdown="0",paused=False,missed=0)

def rules(s,record):
    base,market=MARKETS[s]
    require(record["currency"]=="USD" and record["base"]==base,"instrument")
    v=record["rules"]
    require(all(sim.decimal(v[k],positive=True)>0 for k in ("step","min_quantity","min_notional")),"lot")
    return dict(market=market,base=base,currency="USD",step=v["step"],min_quantity=v["min_quantity"],
                min_notional=v["min_notional"],fee_fraction=".008",minimum_fee=".05",slippage=".0005")

def step(w,key,plan,books,cut,end):
    mode,arm=key.split("/")
    mult=2 if mode=="stress" else 1
    pos=w["position"]
    pick=plan["picks"].get(arm)
    if not pos and (not pick or w["paused"] or arm=="cash" or (arm=="passive" and w["closed"])):
        return dict(action="wait",reason="cash")
    source=pos or pick
    m=source["market"]
    if pos:w["nav"]=None
    try:
        require(plan["at"]<=cut<end<=cut+35,"deadline")
        require(m==MARKETS[source["symbol"]][1] and m in books,"no_book")
        rec=books[m]
        q=rec["quote"]
        sim.fresh(q,cut,end)
        require(float(q["received_at"])<=rec["at"]<=end,"timestamp")
        order=rules(source["symbol"],rec)
        cash=D(w["cash"])
        if pos:
            require(order==pos["rules"] and pos["opened"]<=cut,"lot_changed")
            proceeds,fee=sim.settle(order,D(pos["qty"]),"sell",q,None,mult)
            require(proceeds>0,"dust")
            paid=D(pos["paid"])
            nav=cash+proceeds
            peak=max(nav,D(w["peak"]))
            dd=1-nav/peak
            w.update(peak=str(peak),nav=str(nav),drawdown=str(max(dd,D(w["drawdown"]))),
                     paused=w["paused"] or dd>=D(".02"))
            if pos.get("exit"):
                require(pos["trigger"]<=cut,"old_exit_price")
                net=proceeds-paid
                w.update(position=None,cash=str(nav),closed=w["closed"]+1,wins=w["wins"]+int(net>0),
                         fees=str(D(w["fees"])+fee),realized=str(D(w["realized"])+net))
                return dict(action="sell",id=pos["id"],reason=pos["exit"],market=m,net=str(net),fee=str(fee))
            reason=("protection" if w["paused"] or proceeds<=paid*D(".97") else
                    "expiry" if pos["expires"] and cut>=pos["expires"] else None)
            if reason:pos.update(exit=reason,trigger=end)
            return dict(action="trigger" if reason else "hold",id=pos["id"],reason=reason,market=m)
        require(plan["bar"]<=plan["at"] and end<=min(plan["at"]+35,plan["bar"]+3600),"expired")
        budget=min(D("15"),cash*D(".15"))
        bid,ask=D(q["bid"]),D(q["ask"])
        lot=D(order["step"])
        qty=(budget*D(".95")/ask/lot).to_integral_value(rounding=ROUND_FLOOR)*lot
        require(0<bid<=ask<=bid*D("1.002") and min(D(q["bid_size"]),D(q["ask_size"]))>=qty*3,"liquidity")
        paid,fee=sim.settle(order,qty,"buy",q,None,mult)
        sold,_=sim.settle(order,qty,"sell",q,None,mult)
        nav=cash-paid+sold
        dd=1-nav/D(w["peak"])
        require(0<paid<=budget and sold>paid*D(".97") and dd<D(".02"),"initial_risk")
        if arm!="passive":
            edge=D(str(pick["edge"]))
            left=min(edge,(1+edge)*D(str(pick["close"]))/ask-1)
            require(left>D("1.25")*(1-sold/paid),"depleted")
        ident=paired15.pack([VERSION,key,plan["bar"],plan["input"],m])[1]
        w.update(cash=str(cash-paid),nav=str(nav),drawdown=str(max(dd,D(w["drawdown"]))),
            fees=str(D(w["fees"])+fee),position=dict(symbol=pick["symbol"],market=m,id=ident,
            paid=str(paid),qty=str(qty),opened=end,rules=order,expires=end+3600*pick["hours"] if pick["hours"] else None))
        return dict(action="buy",market=m,id=ident,paid=str(paid),qty=str(qty),fee=str(fee))
    except (ValueError,KeyError,TypeError,ArithmeticError) as ex:
        w["missed"]+=1
        return dict(action="wait",market=m,reason=str(ex)[:40] if isinstance(ex,ValueError) else "invalid")
