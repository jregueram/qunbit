"""Frozen long-only SOL/ADA rotation. Isolated from the live order path."""
from hashlib import sha256
from pathlib import Path
from statistics import stdev
from math import log
import json
from scripts.strategy_archive import DAY, ROOT, piece, utc, date

PROTOCOL="98057259342c0f4e21bfe4e7880e7ce67812245f36d1389f7b2450b4c7d89e98"
ANCHOR=utc("2022-12-30")
ASSETS=("SOL","ADA")


def schedule(t,closes):
    if any(len(series)!=len(t) for series in closes) or any(b-a!=DAY for a,b in zip(t,t[1:])):
        raise ValueError("alignment")
    decisions=[]
    target=None
    for i,day in enumerate(t):
        if i>=199 and day>=ANCHOR and (day-ANCHOR)%(28*DAY)==0:
            target=None
            best=0
            for j,p in enumerate(closes):
                momentum=p[i]/p[i-90]-1
                if momentum<=0 or p[i]<=sum(p[i-199:i+1])/200:continue
                vol=stdev(log(p[k]/p[k-1]) for k in range(i-29,i+1))
                if vol>0 and momentum/vol>best:
                    best=momentum/vol
                    target=j
        decisions.append(target)
    return decisions


def run(prices,signals,start,end,cost,passive=False):
    cash=100.
    peak=100.
    qty=[0.,0.]
    fees=0.
    losses=[0.,0.]
    trades=[]
    def value(i,column):
        return cash+sum(qty[j]*prices[j][i][column] for j in range(2))
    for i in range(start,end+1):
        target=signals[i-2]
        wanted=[i<end and (passive or target==j) for j in range(2)]
        for j in range(2):
            if qty[j] and not wanted[j]:
                gross=prices[j][i][1]*qty[j]
                fees+=gross*cost
                cash+=gross*(1-cost)
                trades.append([date(prices[j][i][0]),ASSETS[j],"sell",qty[j],gross])
                qty[j]=0.
        for j in range(2):
            if wanted[j] and not qty[j]:
                debit=10. if passive else value(i,1)*.2
                gross=debit/(1+cost)
                cash-=debit
                fees+=gross*cost
                qty[j]=gross/prices[j][i][1]
                trades.append([date(prices[j][i][0]),ASSETS[j],"buy",qty[j],gross])
        if cash<0:raise ValueError("unfunded")
        nav=value(i,1)
        peak=max(peak,nav)
        for j,column in enumerate([1,3]):
            losses[j]=min(losses[j],100*(value(i,column)/peak-1))
    if any(qty):raise ValueError("open end")
    return dict(net=cash-100,entries=len(trades)//2,fees=fees,dd=losses[0],low_dd=losses[1],trades=trades)


def period(venue,first,end):
    a,b=utc(first),utc(end)
    # Request only the necessary preceding observations for each window.
    origin=utc("2022-06-01") if a==utc("2023-01-01") else a-240*DAY
    stride=(950 if venue=="Bitstamp" else 280)*DAY
    inputs=[]
    prices=[]
    t=list(range(origin,b+DAY,DAY))
    for symbol in ASSETS:
        series=[]
        for begin in range(origin,b+DAY,stride):
            rows,info=piece(venue,symbol,begin,min(b+DAY,begin+stride))
            series.extend(rows)
            inputs.append(info)
        if [x[0] for x in series]!=t:raise ValueError("coverage")
        prices.append(series)
    signals=schedule(t,[[x[2] for x in series] for series in prices])
    start=t.index(a)
    if start<201:raise ValueError("warmup")
    modes={name:{k:run(prices,signals,start,len(t)-1,cost,k=="hold") for k in ("rotation","hold")}
           for name,cost in (("base",.009),("stress",.014))}
    def ratio(row):return row["net"]/max(abs(row["low_dd"]),1)
    x,y=modes["stress"].values()
    passed=x["net"]>0 and x["entries"]>=4 and x["low_dd"]>-25 and ratio(x)>ratio(y)
    return dict(modes,qualified=passed,inputs=inputs)


def study():
    if sha256(Path(__file__).with_name("strategy_protocol_v3.md").read_bytes()).hexdigest()!=PROTOCOL:
        raise ValueError("changed protocol")
    result=dict(protocol=PROTOCOL,rule="SOL/ADA 90-30-200",outcomes=[])
    for first,end in [("2023-01-01","2025-01-01"),("2025-01-01","2026-12-18")]:
        for venue in ("Coinbase","Bitstamp"):
            try:
                sample=period(venue,first,end)
            except ValueError as e:
                sample=dict(qualified=False,incomplete=str(e))
            result["outcomes"].append(dict(sample,venue=venue,start=first,end=end))
    result["qualified"]=all(s["qualified"] for s in result["outcomes"])
    return result

if __name__=="__main__":
    result=study()
    with (ROOT/"study3.json").open("x",encoding="utf8") as f:json.dump(result,f,indent=2)
    for s in result["outcomes"]:
        print(s["venue"],s["start"],s.get("incomplete") or [
            (k,round(v["net"],2),round(v["low_dd"],2),v["entries"]) for k,v in s["stress"].items()],s["qualified"])
