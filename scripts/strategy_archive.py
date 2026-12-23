"""Public USD daily candles for the frozen study. Excludes incomplete bars and partial histories."""
import datetime as dt
import hashlib
import json
import time
from pathlib import Path
from urllib.request import Request, urlopen

ROOT=Path('data/qunbit-v02/strategy-study/dual')
DAY=86400
def utc(text):
    return int(dt.datetime.fromisoformat(text+'T00:00:00+00:00').timestamp())
def date(t):
    return dt.datetime.fromtimestamp(t,dt.timezone.utc).date().isoformat()
START=utc('2018-01-01')
END=utc('2025-01-01')
SYMBOLS=('BTC','ETH')

def piece(source,symbol,a,b):
    if source=='Bitstamp':
        url=f'https://www.bitstamp.net/api/v2/ohlc/{symbol.lower()}usd/?step=86400&limit={(b-a)//DAY}&end={b-DAY}'
    elif source=='Coinbase':
        url=f'https://api.exchange.coinbase.com/products/{symbol}-USD/candles?granularity=86400&start={date(a)}&end={date(b)}'
    else: raise ValueError('venue')
    path=ROOT/f'{source}-{symbol}-{date(a)}-{date(b)}.json'
    if not path.exists():
        for i in range(3):
            try:
                time.sleep(.6+i*2)
                raw=urlopen(Request(url,headers={'User-Agent':'Qunbit-Research/1.0'}),timeout=15).read()
                payload=json.loads(raw)
                if not isinstance(payload,list if source=='Coinbase' else dict):raise ValueError('format')
                path.write_bytes(raw)
                break
            except Exception as e:
                if i==2:raise
    raw=path.read_bytes()
    obj=json.loads(raw)
    if source=='Bitstamp':
        if obj['data']['pair']!=symbol+'/USD':raise ValueError('pair')
        rows=[[int(q['timestamp']),float(q['open']),float(q['close']),float(q['low']),float(q['high']),float(q['volume'])] for q in obj['data']['ohlc']]
    else:rows=[[int(t),float(o),float(c),float(l),float(h),float(v)] for t,l,h,o,c,v in obj]
    rows=sorted(x for x in rows if a<=x[0]<b)
    if [r[0] for r in rows]!=list(range(a,b,DAY)): raise ValueError(('gap',symbol,date(a),date(b),len(rows)))
    if not all(0<l<=min(o,c)<=max(o,c)<=h<1e8 and 0<v<1e10 for _,o,c,l,h,v in rows):raise ValueError('OHLCV')
    return rows,dict(url=url,sha256=hashlib.sha256(raw).hexdigest(),n=len(rows))
def load(source):
    ROOT.mkdir(exist_ok=True,parents=True)
    length=DAY*(950 if source=='Bitstamp' else 280)
    inputs=[]
    data=[]
    for sym in SYMBOLS:
        history=[]
        for a in range(START,END,length):
            sample,meta=piece(source,sym,a,min(a+length,END))
            history.extend(sample)
            inputs.append(meta)
        data.append(history)
    return data,inputs
if __name__=='__main__':
    for s in ('Bitstamp','Coinbase'):
        data,inputs=load(s)
        print(s,[len(x) for x in data],len(inputs),flush=True)