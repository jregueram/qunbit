"""Separate public-data research. Never imports the order engine."""
from scripts.strategy_market_sample import ROOT,ASSETS
import numpy as np
from datetime import datetime,timezone
import json

def smooth(x,n,a=None):
    a=a or 2/(n+1)
    y=x.astype(float).copy()
    for i in range(1,len(y)):
        y[i]=a*x[i]+(1-a)*y[i-1]
    return y

def window(x,n,fn=np.mean):
    out=np.full(x.shape,np.nan)
    out[n-1:]=fn(np.lib.stride_tricks.sliding_window_view(x,n,axis=0),axis=-1)
    return out

def latch(on,off):
    held=np.zeros_like(on)
    for i in range(len(on)):
        held[i]=(held[i-1]|on[i])&~off[i]
    return held

def signals(x):
    mean=window(x,20)
    sd=window(x,20,np.std)
    delta=np.diff(x,axis=0,prepend=x[:1])
    gain=smooth(np.maximum(delta,0),14,1/14)
    rsi=100*gain/np.maximum(smooth(abs(delta),14,1/14),1e-15)
    macd=smooth(x,12)-smooth(x,26)
    prev=np.vstack([x[:1],x[:-1]])
    mom=x>np.vstack([x[:60],x[:-60]])
    vol=window(delta/prev,20,np.std)
    trend=window(x,50)>window(x,200)
    return {'SMA 50/200':trend,'SMA 10/50':window(x,10)>window(x,50),
        'EMA 12/26':macd>0,'MACD 12/26/9':macd>smooth(macd,9),
        'Momentum 60':mom,'Momentum con filtro de volatilidad':mom&(vol<window(vol,60)),
        'Ruptura 55/20':latch(x>window(prev,55,np.max),x<window(prev,20,np.min)),
        'RSI 14':latch(rsi<30,rsi>=50),
        'Bollinger 20':latch(x<mean-2*sd,x>=mean),
        'RSI en tendencia':latch((rsi<40)&trend,(rsi>=60)|~trend),
        'Consenso':(trend.astype(int)+mom+(macd>0))>=2,
        'Mantener':np.ones_like(x,dtype=bool),'Efectivo':np.zeros_like(x,dtype=bool)}

def run(o,h,a,b,cost):
    # Six independent sleeves. Signal at t-2, execution at open t, liquidation at open b.
    pos=h[a-2:b-2].astype(int)
    transitions=np.diff(pos,axis=0,prepend=np.zeros_like(pos[:1]))
    gross=np.where(pos,o[a+1:b+1]/o[a:b],1.)
    growth=gross*(1-cost)**abs(transitions)
    growth[-1]*=(1-cost)**pos[-1]
    curves=np.cumprod(growth,axis=0)
    portfolio=np.r_[1.,curves.mean(axis=1)]
    return dict(net=round(100*(portfolio[-1]-1),3),
        drawdown=round(100*min(portfolio/np.maximum.accumulate(portfolio)-1),3),
        entries=int((transitions>0).sum()),positive_assets=int((curves[-1]>1).sum()))

def study(minutes):
    files=[json.loads((ROOT/f'{s}-{minutes}.json').read_text()) for s in ASSETS]
    rows=np.asarray([f['rows'] for f in files],float).transpose(1,0,2)
    t=rows[:,:,0]
    if not (np.all(t==t[:,:1]) and np.all(np.diff(t[:,0])==60*minutes) and
            np.all(np.isfinite(rows)) and np.all(rows[:,:,1:5]>0)):
        raise ValueError('Invalid market data')
    o=rows[:,:,1]
    x=rows[:,:,4]
    names=signals(x)
    dates=lambda i:datetime.fromtimestamp(t[i,0],timezone.utc).isoformat()
    def score(a,b,c):return {k:run(o,h,a,b,c) for k,h in names.items()}
    train=score(202,440,.009)
    validation=score(440,560,.009)
    candidates=[k for k in list(names)[:-2] if all(v[k]['net']>max(0,v['Mantener']['net'])
        and v[k]['entries']>=6 and v[k]['drawdown']>=-20 for v in (train,validation))]
    chosen=max(candidates,key=lambda k:validation[k]['net'],default='Efectivo')
    test=score(560,len(o)-1,.009)
    stress=score(560,len(o)-1,.014)
    return dict(minutes=minutes,dates=list(map(dates,[0,202,440,560,len(o)-1])),
        inputs=[(f['url'],f['sha256']) for f in files],chosen=chosen,train=train,
        validation=validation,test=test,stress=stress,
        latest={k:[sym for sym,on in zip(ASSETS,h[-1]) if on] for k,h in names.items()})

if __name__=='__main__':
    results=[study(i) for i in (1440,240)]
    (ROOT/'validation.json').write_text(json.dumps(results,indent=2))
    for v in results:
        print(v['minutes'],v['chosen'],v['dates'])
        for k,a in v['test'].items():print(k,a['net'],a['drawdown'],a['entries'],v['stress'][k]['net'])
