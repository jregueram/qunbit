"""Portable, fixed-protocol, public OHLC strategy research. No order authority.
Signals use close t-2, execution uses open t. Test windows never select parameters.
All amounts represent an independent $100 paper study, $20 notional, long/cash.
"""
import hashlib
import json
import math
import random

KIND="public_quant_grid_v1"
VERSION=1
FAMILIES=("trend","momentum","breakout","reversion")
COSTS=(90,140)
SIZE=20.0
MIN_FEE=.05

def grid(family):
    if family=="trend":
        return [(a,b,0) for a in (3,5,8,10,12,15,20,24,30,40,50) for b in (30,40,50,60,75,90,100,120,150,180,200) if b>=2*a]
    if family=="momentum":
        return [(a,b,c) for a in (3,5,8,12,16,24,32,48,60,90) for b in (0,50,100,200,400) for c in (0,50,100,200)]
    if family=="breakout":
        return [(a,b,0) for a in (10,15,20,30,40,55,70,90,120) for b in (3,5,8,10,15,20,30,40,55) if b<a]
    if family=="reversion":
        return [(a,b,c) for a in (5,8,12,16,20,30,40,60) for b in (50,100,150,200,300,500) for c in (0,50,100,200)]
    raise ValueError("family")

def digest(o,c):
    return hashlib.sha256(json.dumps([o,c],separators=(",",":")).encode("ascii")).hexdigest()

def admissible(p):
    if not isinstance(p,dict) or set(p)!={"version","family","digest","o","c"} or type(p["version"]) is not int or p["version"]!=VERSION or p["family"] not in FAMILIES:
        return False
    o,c=p["o"],p["c"]
    return (isinstance(o,list) and isinstance(c,list) and 650<=len(o)==len(c)<=720
            and all(type(x) is int and 1<=x<=1000000000 for x in o+c)
            and p["digest"]==digest(o,c))

def windows(n):
    # Frozen split: warmup 200, discovery 150, validation 90, three untouched
    # chronological historical test slices. The final bar is an execution open.
    a,b=440,n-1
    return [(202,350),(350,a)]+[(a+(b-a)*i//3,a+(b-a)*(i+1)//3) for i in range(3)]

class Signals:
    def __init__(self,close):
        self.c=close
        self.prefix=[0]
        for v in close:self.prefix.append(self.prefix[-1]+v)
        self.smas={}
        self.ranges={}
    def sma(self,n):
        if n not in self.smas:
            p=self.prefix
            self.smas[n]=[None if i+1<n else (p[i+1]-p[i+1-n])/n for i in range(len(self.c))]
        return self.smas[n]
    def extrema(self,n,maximum):
        key=(n,maximum)
        if key not in self.ranges:
            fn=max if maximum else min
            self.ranges[key]=[None if i<n else fn(self.c[i-n:i]) for i in range(len(self.c))]
        return self.ranges[key]
    def generate(self,family,param):
        a,b,c=param; x=self.c
        if family=="trend":
            fast,slow=self.sma(a),self.sma(b)
            return [f is not None and s is not None and f>s for f,s in zip(fast,slow)]
        if family=="momentum":
            m=self.sma(c) if c else None
            return [i>=a and x[i]*10000>x[i-a]*(10000+b) and (m is None or (m[i] is not None and x[i]>m[i])) for i in range(len(x))]
        if family=="breakout":
            high,low=self.extrema(a,True),self.extrema(b,False)
            on=False;out=[]
            for i,v in enumerate(x):
                if on and low[i] is not None and v<low[i]:on=False
                elif not on and high[i] is not None and v>high[i]:on=True
                out.append(on)
            return out
        if family=="reversion":
            m=self.sma(a);trend=self.sma(c) if c else None
            on=False;out=[]
            for i,v in enumerate(x):
                permitted=trend is None or (trend[i] is not None and v>=trend[i])
                if not permitted or (m[i] is not None and v>=m[i]):on=False
                elif m[i] is not None and v*10000<m[i]*(10000-b):on=True
                out.append(on)
            return out
        raise ValueError("family")

def sim(o,signal,a,b,cost_bp,details=False):
    cash=100.;units=0.;debit=0.;peak=100.;dd=0.;trades=0;profits=0.;losses=0.
    prev=100.;increments=[]
    rate=cost_bp/10000
    for t in range(a,b+1):
        px=o[t]
        want=t<b and signal[t-2]
        if units and not want:
            gross=units*px
            proceeds=gross-max(MIN_FEE,gross*rate)
            cash+=proceeds
            pnl=proceeds-debit
            if pnl>=0:profits+=pnl
            else:losses-=pnl
            trades+=1;units=0.;debit=0.
        elif not units and want and cash>=SIZE+max(MIN_FEE,SIZE*rate):
            debit=SIZE+max(MIN_FEE,SIZE*rate)
            cash-=debit;units=SIZE/px
        nav=cash+units*px-(max(MIN_FEE,units*px*rate) if units else 0.)
        peak=max(peak,nav);dd=min(dd,nav/peak-1.)
        if details:increments.append(round((nav-prev)*100));prev=nav
    # Return bps on $100, maximum drawdown bps, round trips, capped PF x100.
    row=[round((cash-100)*100),round(dd*10000),trades, min(9999,round(100*profits/losses)) if losses else (9999 if profits else 0)]
    return (row,increments) if details else row

def rank(train,val,idx):
    # Stress costs only; train and validation must both support the signal.
    # No test outcome is ever used to choose a parameter.
    good=train[0]>0 and val[0]>0 and train[2]>=2 and val[2]>=2 and min(train[1],val[1])>=-1500
    score=min(train[0],val[0])+min(train[1],val[1])//4
    return (int(good),score,train[0]+val[0],-idx)

def selected(p):
    o,c=p["o"],p["c"];family=p["family"]
    s=Signals(c);w=windows(len(o))
    best=None;choice=-1
    for idx,param in enumerate(grid(family)):
        h=s.generate(family,param)
        a=sim(o,h,*w[0],COSTS[1]);b=sim(o,h,*w[1],COSTS[1])
        score=rank(a,b,idx)
        if best is None or score>best:best=score;choice=idx
    return choice

def bootstrap(v,seed):
    # Descriptive moving-block resampling of stress-cost NAV changes, not a
    # confidence interval for the future. Block length six, fixed 256 samples.
    if not v:return [0,0,0]
    rng=random.Random(seed);n=len(v);totals=[]
    for _ in range(256):
        acc=0;left=n
        while left:
            start=rng.randrange(n);width=min(6,left)
            acc+=sum(v[(start+j)%n] for j in range(width));left-=width
        totals.append(acc)
    totals.sort()
    return [totals[12],totals[127],sum(x>0 for x in totals)]

def evaluate(p,idx):
    if not admissible(p):raise ValueError("public dataset")
    params=grid(p["family"])
    if type(idx) is not int or not 0<=idx<len(params):raise ValueError("candidate")
    o,c=p["o"],p["c"];h=Signals(c).generate(p["family"],params[idx])
    w=windows(len(o));metrics=[];changes=[]
    for j,(a,b) in enumerate(w):
        base=sim(o,h,a,b,COSTS[0]);stress,inc=sim(o,h,a,b,COSTS[1],True)
        hold=sim(o,[True]*len(o),a,b,COSTS[1])
        metrics.append([base,stress,hold])
        if j>=2:changes.extend(inc)
    boot=bootstrap(changes,int(p["digest"][:16],16)+idx)
    return {"version":VERSION,"candidate":idx,"tested":len(params),"metrics":metrics,"bootstrap":boot}

def solve(p):
    if not admissible(p):raise ValueError("public dataset")
    return evaluate(p,selected(p))

def qualified(result):
    a,b,*tests=[x[1] for x in result["metrics"]]
    return (a[0]>0 and b[0]>0 and a[2]>=2 and b[2]>=2 and min(a[1],b[1])>=-1500
            and all(x[0]>0 and x[1]>=-1500 for x in tests)
            and sum(x[2] for x in tests)>=6 and result["bootstrap"][0]>0
            and sum(x[0] for x in tests)>sum(x[2][0] for x in result["metrics"][2:]))

def verify(p,result,full=False):
    try:
        if not isinstance(result,dict) or set(result)!={"version","candidate","tested","metrics","bootstrap"}:
            return False
        expected=evaluate(p,result["candidate"])
        if json.dumps(expected,sort_keys=True)!=json.dumps(result,sort_keys=True):return False
        return not full or selected(p)==result["candidate"]
    except (ValueError,TypeError,KeyError,IndexError,OverflowError):
        return False
