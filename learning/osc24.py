"""OSC24.1. Causal shadow signals only. Inputs must contain 120 closed OHLCV bars."""
from decimal import Decimal
from hashlib import sha256
import json
import math
from statistics import fmean


VERSION = "OSC24.1"
NAMES = ("kama", "mfi", "cci")
HOLD = {"kama":16, "mfi":6, "cci":12}


def _number(value):
    if type(value) not in (int, float, Decimal):
        raise ValueError("numeric")
    try:
        x = float(value)
    except ArithmeticError as exc:
        raise ValueError("numeric") from exc
    if not math.isfinite(x) or abs(x) > 1e60:
        raise ValueError("nonfinite")
    return x


def _window(rows, asof, interval):
    step = _number(interval)
    if not (step >= 1 and step.is_integer() and isinstance(rows, (list,tuple)) and len(rows)>=120):
        raise ValueError("history")
    window = []
    for raw in rows[-120:]:
        if not isinstance(raw,(tuple,list)) or len(raw)!=6:
            raise ValueError("candle")
        t,o,h,l,c,v = map(_number,raw)
        if t<0 or t>2**53-1 or not t.is_integer() or (window and t-window[-1][0]!=step):
            raise ValueError("gap")
        if not (1e-60<=l<=min(o,c)<=max(o,c)<=h and v>=0):
            raise ValueError("ohlcv")
        window.append((int(t),o,h,l,c,v))
    if _number(asof)!=window[-1][0]:
        raise ValueError("stale_or_future")
    return window


def _kama(prices, n):
    prior = current = fmean(prices[:n])
    for i in range(n,len(prices)):
        total = math.fsum(abs(prices[j]-prices[j-1]) for j in range(i-n+1,i+1))
        efficiency = abs(prices[i]-prices[i-n])/total if total else 0.
        alpha = (2/31+efficiency*(2/3-2/31))**2
        prior, current = current, current + alpha*(prices[i]-current)
    return prior,current


def _oscillators(rows):
    typical = [(r[2]+r[3]+r[4])/3 for r in rows[-20:]]
    up,down = [],[]
    for i in range(-14,0):
        flow = typical[i]*rows[i][5]
        if typical[i]>typical[i-1]:
            up.append(flow)
        elif typical[i]<typical[i-1]:
            down.append(flow)
    pos,neg = math.fsum(up),math.fsum(down)
    mfi = 100*pos/(pos+neg) if pos+neg>0 else None
    high = max(x[2] for x in rows[-14:])
    low = min(x[3] for x in rows[-14:])
    williams = -100*(high-rows[-1][4])/(high-low) if high>low else None
    center = fmean(typical)
    deviation = fmean(abs(p-center) for p in typical)
    cci = (typical[-1]-center)/(.015*deviation) if deviation>0 and max(typical)>min(typical) else None
    return mfi,williams,cci


def decide(rows, asof, interval, symbol):
    """No I/O. asof equals the last close timestamp. interval is seconds per bar."""
    if not isinstance(symbol,str) or not symbol:
        raise ValueError("symbol")
    bars = _window(rows,asof,interval)
    prices = [row[4] for row in bars]
    encoded = json.dumps([VERSION,symbol,bars],separators=(",",":"),allow_nan=False)
    digest = sha256(encoded.encode("utf-8")).hexdigest()
    def signal(name,valid,buy,leave,score,**features):
        return dict(valid=valid,buy=bool(valid and buy and not leave),
                    exit=bool(valid and leave),score=float(score) if valid else 0.,
                    max_bars=HOLD[name],reason=name if valid else "undefined_indicator",
                    version=VERSION,bar=bars[-1][0],digest=digest,**features)

    p = prices[-1]
    prev_fast, fast = _kama(prices,10)
    prev_slow, slow = _kama(prices,30)
    kama = signal("kama",max(prices)>min(prices),
                  prev_fast<=prev_slow and fast>slow>prev_slow and p>fast,
                  fast<=slow or p<=slow,fast/slow-1,fast=fast,slow=slow,
                  prior_fast=prev_fast,prior_slow=prev_slow)

    prev_m,prev_w,prev_c = _oscillators(bars[:-1])
    m,w,c = _oscillators(bars)
    goal = fmean(prices[-20:])
    gain = goal/p-1
    ok = None not in (prev_m,prev_w,m,w)
    money = signal("mfi",ok,
                   ok and prev_w<=-80<w and prev_m<=30 and m>prev_m and gain>.018,
                   ok and (p>=goal or m>=70 or w<=-95),gain,
                   mfi=m,prior_mfi=prev_m,williams=w,prior_williams=prev_w,target=goal)

    ma = fmean(prices[-48:])
    ok = c is not None and prev_c is not None
    channel = signal("cci",ok,
                     ok and prev_c<=100<c and p>ma>fmean(prices[-49:-1]),
                     ok and (c<=0 or p<=ma),c,cci=c,prior_cci=prev_c,ma=ma)
    return dict(kama=kama,mfi=money,cci=channel)
