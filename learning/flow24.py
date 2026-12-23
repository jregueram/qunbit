"""Single-inventory USDT research. No conversion, routing or order authority."""
from decimal import Decimal as D, ROUND_FLOOR
from statistics import fmean, pstdev
import math
import re

from learning import paired15 as paired
from learning.selection21 import fresh, settle, require
from paper_trading.native_currency import decimal

VERSION = "flow24.1"
INITIAL = "92.35"
# Frozen cross-venue exclusions by instrument name, corrected before first live run.
EXCLUDED = frozenset('AAPLON AAPLX ABBVX ABTON ABTX ACNON ACNX AGGON AMDON AMZNON AMZNX ANTON ANTX AVGOON AVGOX AZNX BABAON BTGOON BTS CMCSAX COINON COINX CRCLON CRCLX CRWDX CSCOON CSCOX CVXON DFDVX DHRX DRAMG DRAMON EWYG EWYON GLDON GLDX GOOGLON GOOGLX HDX HONX HOODON HOODX IAUON IEFAON INTWG IVVG JPMON KOON KORUG KOX LLYON LLYX LMTON MAON MAX MCDON MCDX METAON METAX MSFTON MSTRON MSTRX MUUG MVLLG NFLXON NFLXX NVDAON NVDAX PEPON PEPX PGON PGX PLTRON PMX QQQG QQQON QQQX SBETON SBUXON SKHYON SLVON SMHG SNXXG SOXLG SOXSG SOXXON SPCXON SPCXX SPYG SPYON SPYX TLTON TQQQG TQQQX TSLAON TSLAX UNHON UNHX VOOG VTIX'.split())
ARMS = ("stair", "shock", "momentum", "cash")
KEYS = tuple(f"{s}/{k}" for s in ("normal", "stress") for k in ARMS)
FIELDS = ("market", "base", "currency", "step", "min_quantity", "min_notional",
          "fee_fraction", "minimum_fee", "slippage")


def wallet():
    return dict(cash=INITIAL, nav=INITIAL, peak=INITIAL, drawdown="0", realized="0",
                closed=0, wins=0, position=None, paused=False, missed=0,
                fees="0", turnover="0", exposure_s=0, last=None, worst_gap=0)


def rules(e):
    base=e["base"]
    require(isinstance(base,str) and re.fullmatch("[A-Z0-9]{2,18}",base)
            and base not in EXCLUDED and base not in ("USDC","USDT","USD","EUR","CHF","DAI","FDUSD","USDE","TUSD","USD1","USDD","PYUSD")
            and not re.search(r"([2-9][LS]|BULL|BEAR|UP|DOWN|ON|XSTOCK)$",base)
            and e["market"] in ("gate:"+base+"_USDT", "mexc:"+base+"USDT")
            and e["currency"]=="USDT" and e["version"]==paired.VERSION,"identity")
    order={k:e[k] for k in FIELDS}
    for k in FIELDS[3:]:
        decimal(order[k],positive=True)
    require(D(str(order["minimum_fee"]))>=D(".05") and D(str(order["slippage"]))>=D(".0005")
            and D(str(order["fee_fraction"]))>=D(".001"),"fee_floor")
    return order


def signal(e,parent,cut):
    """No execution quote, outcome or future bar may choose the arm or asset."""
    order=rules(e)
    bars=e["closed_bars"]
    require(len(bars)==40 and bars[-1][0]==e["bar"]==int(cut//300)*300
            and all(b[0]-a[0]==300 for a,b in zip(bars,bars[1:]))
            and all(t<=seen<=cut and math.isfinite(p) and p>0 for t,p,seen in bars),"history")
    p=[v for _,v,_ in bars]
    returns=[v/u-1 for u,v in zip(p,p[1:])]
    six=p[-1]/p[-7]-1
    candidates={"momentum":p[-1]/p[-6]-1}
    if (six>=.02 and sum(v>0 for v in returns[-6:])>=4 and returns[-1]>0
        and max(map(abs,returns[-6:]))<=.015 and fmean(p[-6:])>fmean(p[-24:])):
        candidates["stair"]=six
    loss=1-p[-2]/p[-5]
    if (loss>=max(.03,2*pstdev(returns[-34:-4]))
        and p[-2]<p[-1]<=(p[-5]+p[-2])/2):
        candidates["shock"]=p[-5]/p[-1]-1
    floor=2.5*(max(float(e["fee_fraction"]),float(e["minimum_fee"])/10)+float(e["slippage"]))
    return dict(rules=order,bar=e["bar"],close=p[-1],parent=parent,
                room={k:v for k,v in candidates.items() if v>floor})


def choose(entries,cut):
    choices={}
    for s in entries:
        for arm,room in s["room"].items():
            if arm not in choices and s["bar"]==int(cut//300)*300:
                choices[arm]=s
    return choices


def book_for(order,item,cut,end):
    require(item is not None,"no_book")
    require((item["base"],item["currency"],item["market"])==
            (order["base"],"USDT",order["market"]),"identity")
    require(all(decimal(item["rules"][k],positive=True)==decimal(order[k],positive=True)
                for k in ("step","min_quantity","min_notional")),"lot_change")
    q=item["quote"]
    fresh(q,cut,end)
    require(float(q["received_at"])<=item["at"]<=end,"time")
    return q


def step(w,key,pick,books,cut,end):
    if w["last"] is not None and cut<w["last"]:
        return dict(action="wait",reason="clock")
    mode,arm=key.split("/")
    mult=2 if mode=="stress" else 1
    pos=w["position"]
    if not pos and (w["paused"] or pick is None or arm=="cash"):
        return dict(action="wait",reason="flat")
    order=pos["rules"] if pos else pick["rules"]
    m=order["market"]
    cash=D(w["cash"])
    if pos:w["nav"]=None
    try:
        require(0<end-cut<=30,"deadline")
        q=book_for(order,books.get(m),cut,end)
        if pos:
            require(pos["opened"]<=cut,"time")
            qty=D(pos["qty"])
            sold,fee=settle(order,qty,"sell",q,None,mult)
            paid=D(pos["paid"])
            value=cash+sold
            peak=max(D(w["peak"]),value)
            dd=1-value/peak
            w.update(peak=str(peak),nav=str(value),drawdown=str(max(dd,D(w["drawdown"]))),
                     paused=w["paused"] or dd>=D(".02"),
                     worst_gap=max(w["worst_gap"],end-w["last"]),last=end)
            why=pos.get("exit") or ("timeout" if cut>=pos["expires"] else None)
            if why:
                require(pos.get("trigger",pos["expires"])<=cut,"new_quote")
                net=sold-paid
                w.update(position=None,cash=str(value),closed=w["closed"]+1,wins=w["wins"]+int(net>0),
                         realized=str(D(w["realized"])+net),fees=str(D(w["fees"])+fee),
                         turnover=str(D(w["turnover"])+sold+fee),
                         exposure_s=w["exposure_s"]+end-pos["opened"])
                return dict(action="sell",reason=why,market=m,net=str(net),qty=str(qty),proceeds=str(sold),
                            fee=str(fee),signal=pos["signal"],opened=pos["opened"])
            why=("protection" if w["paused"] or sold<=paid*D(".97") else
                 "target" if sold>=paid*D("1.01") else None)
            if why:pos.update(exit=why,trigger=end)
            return dict(action="trigger" if why else "hold",market=m,reason=why,signal=pos["signal"])
        require(pick["bar"]<=cut<end<pick["bar"]+300 and arm in pick["room"],"expired")
        ask,bid=D(q["ask"]),D(q["bid"])
        budget=min(D(10),cash*D(".15"))
        lot=D(str(order["step"]))
        qty=(budget*D(".97")/ask/lot).to_integral_value(rounding=ROUND_FLOOR)*lot
        require(ask<=bid*D("1.002") and min(D(q["bid_size"]),D(q["ask_size"]))>=2*qty,"liquidity")
        paid,fee=settle(order,qty,"buy",q,None,mult)
        mark,_=settle(order,qty,"sell",q,None,mult)
        nav=cash-paid+mark
        dd=1-nav/D(w["peak"])
        require(0<paid<=budget and mark>paid*D(".97") and dd<D(".02"),"cost_or_limit")
        gross=D(str(pick["room"][arm]))
        remaining=min(gross,(1+gross)*D(str(pick["close"]))/ask-1)
        require(remaining>D("1.25")*(1-mark/paid),"depleted")
        ident=paired.pack([VERSION,key,pick["parent"],cut])[1]
        w.update(cash=str(cash-paid),nav=str(nav),drawdown=str(max(dd,D(w["drawdown"]))),
                 fees=str(D(w["fees"])+fee),turnover=str(D(w["turnover"])+paid-fee),last=end,
                 position=dict(rules=order,opened=end,expires=end+900,signal=ident,qty=str(qty),paid=str(paid)))
        return dict(action="buy",market=m,signal=ident,qty=str(qty),paid=str(paid),fee=str(fee))
    except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
        w["missed"]+=1
        return dict(action="wait",market=m,reason=str(exc) if isinstance(exc,ValueError) else type(exc).__name__)


def compute(wallets,choices,books,cut,end):
    return {k:step(w,k,choices.get(k.split("/")[1]),books,cut,end) for k,w in wallets.items()}
