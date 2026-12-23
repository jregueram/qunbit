import json,time,hashlib,urllib.request
from pathlib import Path

ROOT=Path('data/qunbit-v02/strategy-study')
ASSETS=['XBT','ETH','SOL','XRP','ADA','LTC']
def collect():
    ROOT.mkdir(exist_ok=True)
    for minutes in (1440,240):
        for symbol in ASSETS:
            url=f'https://api.kraken.com/0/public/OHLC?pair={symbol}USD&interval={minutes}'
            for attempt in range(3):
                try:
                    raw=urllib.request.urlopen(url,timeout=12).read()
                    data=json.loads(raw)
                    assert not data['error']
                    rows=next(v for k,v in data['result'].items() if k!='last')[:-1]
                    assert len(rows)>650 and all(b[0]-a[0]==minutes*60 for a,b in zip(rows,rows[1:]))
                    assert rows[-1][0]+minutes*60<=time.time()
                    name=ROOT/f'{symbol}-{minutes}.json'
                    item=dict(url=url,sha256=hashlib.sha256(raw).hexdigest(),rows=rows,observed=time.time())
                    tmp=name.with_suffix('.tmp')
                    tmp.write_text(json.dumps(item))
                    tmp.replace(name)
                    print(symbol,minutes,len(rows),rows[-1][0],flush=True)
                    break
                except Exception as exc:
                    print(type(exc).__name__,flush=True)
                    time.sleep(3)
            time.sleep(1.3)
if __name__=='__main__':collect()