"""Second candidate. Only the weekly regime specified in strategy_protocol_v2."""
from scripts.strategy_archive import START,END,DAY,ROOT,date,piece,utc
from scripts.strategy_dual import BASKET,CASH,matrix,simulate,window
import json,hashlib
import numpy as np
from pathlib import Path

RULE='BTC ETH SMA200 + LTC BCH SMA50'
SYMS=('BTC','ETH','LTC','BCH')
PROTOCOL='2b9e5f331e5541432cb01d69945ed356073f625bed22d4dd9218ea641938aee8'
def load_history(source):
    length=(950 if source=='Bitstamp' else 280)*DAY
    data=[]
    inputs=[]
    for sym in SYMS:
        history=[]
        for a in range(START,END,length):
            if source=='Coinbase' and a+length<=utc('2022-01-01'):continue
            rows,meta=piece(source,sym,a,min(a+length,END))
            history.extend(rows)
            inputs.append(meta)
        data.append(history)
    return data,inputs

def regime(primary,secondary,t):
    market=(primary>window(primary,200)).all(axis=1)
    asset=secondary>window(secondary,50)
    regime=np.zeros_like(asset)
    for i,stamp in enumerate(t):
        if (int(stamp)//DAY+3)%7==6:
            regime[i]=asset[i]&market[i]
        elif i:regime[i]=regime[i-1]
    return regime

def evaluate(data,start,end):
    t,_,primary=matrix(data[:2])
    alt,o,secondary=matrix(data[2:])
    if not np.array_equal(t,alt):raise ValueError('timestamps')
    a,b=list(t).index(utc(start)),list(t).index(utc(end))
    if a<202:raise ValueError('warmup')
    h=regime(primary,secondary,t)
    signals={RULE:h,BASKET:np.ones_like(h),CASH:np.zeros_like(h)}
    return {m:{k:simulate(o,x,a,b,cost) for k,x in signals.items()} for m,cost in [('base',.009),('stress',.014)]}

def study():
    if hashlib.sha256(Path(__file__).with_name('strategy_protocol_v2.md').read_bytes()).hexdigest()!=PROTOCOL:
        raise ValueError('Protocol changed')
    data,inputs=load_history('Bitstamp')
    train=evaluate(data,'2019-01-01','2022-01-01')
    val=evaluate(data,'2022-01-01','2023-01-01')
    hold=evaluate(data,'2023-01-01','2024-12-31')
    external,extra=load_history('Coinbase')
    repeat=evaluate(external,'2023-01-01','2024-12-31')
    kraken=[]
    for sym in ('XBT','ETH','LTC','BCH'):
        file=(ROOT if sym=='BCH' else ROOT.parent)/(sym+'-1440.json')
        rows=json.loads(file.read_text())['rows']
        kraken.append([[int(x[0]),float(x[1]),float(x[4])] for x in rows])
    start=date(kraken[0][210][0])
    end=date(kraken[0][-1][0])
    recent=evaluate(kraken,start,end)
    def ratio(x):return x['net']/max(1,abs(x['dd']))
    def gate(data):
        a=data['stress'][RULE]
        return a['net']>0 and a['dd']>-25 and a['entries']>=4 and ratio(a)>ratio(data['stress'][BASKET])
    passed=(train['stress'][RULE]['net']>0 and val['stress'][RULE]['net']>val['stress'][BASKET]['net']
            and gate(hold) and gate(repeat))
    return dict(selected=RULE,protocol=PROTOCOL,inputs=inputs+extra,train=train,validation=val,
                Bitstamp=hold,Coinbase=repeat,recent=recent,recent_dates=[start,end],historical_gate=passed)
if __name__=='__main__':
    r=study()
    with (ROOT/'study2.json').open('x') as f:json.dump(r,f,indent=2)
    print(r['historical_gate'])
    for key in ('train','validation','Bitstamp','Coinbase','recent'):
        print(key,r[key]['base'][RULE],r[key]['stress'][RULE],r[key]['stress'][BASKET])