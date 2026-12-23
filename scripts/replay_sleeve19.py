"""Development replay, never evidence of executable depth at historical opens."""
from pathlib import Path
import argparse, gzip, json, time
from decimal import Decimal as D
from collections import Counter
from learning import sleeve19 as sim, observer19 as live
from scripts.compute_campaign import metrics


def freeze(root,dest,interval=5):
    with gzip.open(root/"market-universe.json.gz") as stream:
        venue=json.load(stream)["venues"]["kraken"]
    series={}
    for key in sim.SYMBOLS:
        history=live.candles(key,720,interval)
        row=venue["kraken:"+key]
        if not row.get("manual_available",True):raise ValueError(key)
        history["limits"]=live.rules(dict(row,manual_available=True),key)
        series[key]=history
        time.sleep(1.2)
    with gzip.open(dest,"xt",encoding="utf8") as f:
        json.dump(series,f)
    return series


def frames(data):
    index={k:{v[0]:v for v in s["ohlcv"]} for k,s in data.items()}
    times=sorted(set.intersection(*(set(v) for v in index.values())))
    for i in range(119,len(times)-2):
        t=times[i]
        if times[i+2]-times[i-119]!=121*300:continue
        samples={k:dict(known=t,ohlcv=[bars[x] for x in times[i-119:i+1]]) for k,bars in index.items()}
        signals,ranks=sim.decide(samples,t)
        refs=[]
        for lag in (1,2):
            books={}
            for k,bars in index.items():
                # Indicative next open. No next-bar high, low or volume.
                px=D(str(bars[t+300*lag][1]))
                limit=str(bars[t][5])
                books[k]=dict(data[k]["limits"],bid=str(px*D(".9995")),ask=str(px*D("1.0005")),
                    bid_size=limit,ask_size=limit,bid_at=t+1+300*(lag-1),ask_at=t+1+300*(lag-1),received=t+1+300*(lag-1))
            refs.append(books)
        yield t,signals,ranks,refs


def replay(rows,stress=False,cap=15,delay=False):
    out={}
    for name in sim.ARMS:
        w=sim.new()
        pnl=[]
        fees=volume=invested=missing=dd=duration=longest=0
        by_asset=Counter()
        for t,sig,ranks,refs in rows:
            event=sim.tick(w,name,sig,ranks,refs[int(delay)],t,t+1+300*int(delay),stress,cap)
            fees+=float(event.get("fee",0))
            volume+=float(event.get("value",0))
            invested+=int(w["position"] is not None)
            if event["action"]=="sell":
                net=float(event["net"])
                pnl.append(net)
                by_asset[event["market"]]+=net
            if w["equity"] is None:
                missing+=1
            else:
                gap=1-float(w["equity"])/float(w["peak"])
                dd=max(dd,gap)
                duration=duration+1 if gap>0 else 0
                longest=max(longest,duration)
        out[name]=dict(metrics(pnl),liquidation=w["equity"],open=bool(w["position"]),
                       net_liquidation=None if w["equity"] is None else round(float(w["equity"])-100,4),
                       fees=round(fees,3),turnover=volume/100,exposure=invested/max(len(rows),1),
                       drawdown=dd,underwater_bars=longest,missing_marks=missing,
                       except_best=sum(pnl)-max(pnl,default=0),by_asset=by_asset)
    return out


def main(root,dest,hourly=False):
    series=dest/("hourly19.json.gz" if hourly else "ohlcv19.json.gz")
    if series.exists():
        with gzip.open(series,"rt",encoding="utf8") as f:data=json.load(f)
    else:data=freeze(root,series,60 if hourly else 5)
    source=sim.digest(data)
    if hourly:
        for rec in data.values():
            for bar in rec["ohlcv"]:
                if bar[0]%3600:raise ValueError("misaligned hourly close")
                bar[0]//=12
    rows=list(frames(data))
    assert len(rows)>100
    scale=12 if hourly else 1
    result=dict(source=source,start=rows[0][0]*scale,end=rows[-1][0]*scale,n=len(rows),minutes_per_step=5*scale,
                mode="development_open_proxy_not_fills",rules=live.identity())
    result["normal"]=replay(rows)
    result["stress"]=replay(rows,True,delay=True)
    result["double_cost"]=replay(rows,True)
    result["small"]=replay(rows,cap=10)
    # Leave-one-asset-out: recompute cross-sectional rankings without the asset.
    result["excluded"]={}
    for k in data:
        reduced=[(t,s,r,b) for t,s,r,b in frames({x:v for x,v in data.items() if x!=k})]
        result["excluded"][k]=replay(reduced)
    result["folds"]=[]
    for j in (2,3,4):
        mid=len(rows)*(j-1)//4
        train=replay(rows[:mid-73])
        test=replay(rows[mid:len(rows)*j//4])
        best=max((k for k in sim.signals.NAMES if k!="regime" and not train[k]["open"]),
                 key=lambda k:train[k]["net_usd"],default="cash")
        result["folds"].append(dict(train_end=rows[mid-74][0],test_start=rows[mid][0],
                                    selected=best,test=test))
    (dest/("slow19.json" if hourly else "replay5m19.json")).write_text(json.dumps(result,indent=2))
    for name,r in result["normal"].items():
        print(name,r["closed"],r["net_liquidation"],r["open"],result["stress"][name]["net_liquidation"])


if __name__=="__main__":
    cli=argparse.ArgumentParser()
    cli.add_argument("root",type=Path)
    cli.add_argument("dest",type=Path)
    cli.add_argument("--hourly",action="store_true")
    p=cli.parse_args()
    main(p.root,p.dest,p.hourly)
