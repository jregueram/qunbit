"""Score the frozen rules on future public observations, never issue an order."""
from scripts.strategy_market_sample import ROOT,ASSETS,collect
from scripts.strategy_validation import study
from scripts.physical_effect import report
from pathlib import Path
import json,time,sqlite3,sys,traceback

def advance(previous,signals,prices):
    current={}
    for name,symbols in signals.items():
        old=previous.get(name,{})
        positions={}
        for sym,px in prices.items():
            prior=old.get(sym,dict(wealth=1,held=False,next=False,price=px,trades=0,fees=0))
            value=prior['wealth']*(px/prior['price'] if prior['held'] else 1)
            trade=prior['held']!=prior['next']
            fee=value*.009*trade
            positions[sym]=dict(wealth=value-fee,held=prior['next'],next=sym in symbols,price=px,
                trades=prior['trades']+int(trade),fees=prior['fees']+fee)
        current[name]=positions
    return current

def observe(minutes):
    period=minutes*60
    rows=[json.loads((ROOT/f'{s}-{minutes}.json').read_text()) for s in ASSETS]
    ended=rows[0]['rows'][-1][0]+period
    now=time.time()
    if not 0<=now-ended<period or any(now-f['observed']>900 for f in rows):
        raise ValueError('Sample stale')
    prices={s:float(f['rows'][-1][4]) for s,f in zip(ASSETS,rows)}
    data=study(minutes)
    with sqlite3.connect(ROOT/'forward.sqlite3') as db:
        db.execute("CREATE TABLE IF NOT EXISTS signals(minutes,ended,recorded,body,primary key(minutes,ended))")
        last=db.execute("SELECT ended,body FROM signals WHERE minutes=? order by ended desc limit 1",(minutes,)).fetchone()
        if last and last[0]>=ended:return
        prior=json.loads(last[1]) if last else {}
        # If a bar is missed, price existing exposure at the next observed close, never backfill orders.
        current=advance(prior.get('state',{}),data['latest'],prices)
        scores={k:round(100*(sum(p['wealth']*(1-.009*p['held']) for p in v.values())/len(v)-1),4)
                for k,v in current.items()}
        body=dict(scores=scores,state=current,inputs=data['inputs'],gap=bool(last and ended-last[0]!=period))
        db.execute("INSERT INTO signals VALUES(?,?,?,?)",(minutes,ended,time.time(),json.dumps(body)))

def save(path,data):
    tmp=path.with_suffix('.new')
    tmp.write_text(json.dumps(data,indent=2,ensure_ascii=False),encoding='utf8')
    tmp.replace(path)

def observe_dual(minutes):
    """Save six new BTC/ETH ballots, plus controls, in their own paper research table."""
    from scripts.strategy_dual import rules,book,trade
    items=[json.loads((ROOT/f'{s}-{minutes}.json').read_text()) for s in ('XBT','ETH')]
    now=time.time()
    size=minutes*60
    x,y=[a['rows'] for a in items]
    stamps=[int(row[0]) for row in x]
    if not (len(x)>=650 and stamps==[int(row[0]) for row in y] and
            all(b-a==size for a,b in zip(stamps,stamps[1:])) and
            all(0<=now-f['observed']<900 for f in items)):
        raise ValueError('nonconcurrent research quotes')
    ended=stamps[-1]+size
    if not 0<=now-ended<size:raise ValueError('stale research quote')
    import numpy as np
    px=np.asarray([[float(r[4]) for r in a['rows']] for a in items]).T
    if not (np.isfinite(px).all() and (px>0).all()):raise ValueError('invalid research quote')
    price=px[-1].tolist()
    votes={k:h[-1].tolist() for k,h in rules(px,stamps).items()}
    with sqlite3.connect(ROOT/'forward.sqlite3') as db:
        db.execute("CREATE TABLE IF NOT EXISTS dual(minutes,ended,recorded,body,primary key(minutes,ended))")
        last=db.execute("SELECT ended,recorded,body FROM dual WHERE minutes=? order by ended desc limit 1",(minutes,)).fetchone()
        if last and last[0]>=ended:return
        old=json.loads(last[2]) if last else {}
        gap=bool(last and (ended!=last[0]+size or last[1]>=ended))
        state=old.get('state',{})
        for mode,cost in [('base',.009),('stress',.014)]:
            accounts=state.setdefault(mode,{})
            for k in votes:
                b=accounts.setdefault(k,book())
                hold=[qty>0 for qty in b['qty']]
                target=old['votes'][k] if last and not gap else hold
                trade(b,price,target,cost)
                b['liquidation']=b['nav']-sum(p*q*cost for p,q in zip(price,b['qty']))
        record=dict(votes=votes,prices=price,state=state,gap=gap,hashes=[a['sha256'] for a in items])
        db.execute('INSERT INTO dual VALUES(?,?,?,?)',(minutes,ended,time.time(),json.dumps(record,allow_nan=False)))


def watch(out):
    from scripts.strategy_monitor_report import publish
    next_sample=0
    found=None
    while True:
        try:
            s=report(ROOT.parent)
            save(out/'Comparacion-QPU.json',s)
            receipt=s['primera_intervencion']
            if receipt and receipt['decision_sha256']!=found:
                save(out/'Primera-intervencion-QPU.json',receipt)
                found=receipt['decision_sha256']
            save(ROOT/'watch.json',dict(at=time.time(),next_sample=next_sample,verified=bool(found)))
            publish(out,ROOT.parent,s)
        except Exception:
            traceback.print_exc()
        if time.time()>=next_sample:
            try:
                next_sample=time.time()+900
                collect()
                for minutes in (1440,240):
                    observe(minutes)
                    observe_dual(minutes)
                next_sample=(time.time()//14400+1)*14400+120
                save(ROOT/'watch.json',dict(at=time.time(),next_sample=next_sample,verified=bool(found)))
            except Exception:
                traceback.print_exc()
        time.sleep(45)
if __name__=='__main__':watch(Path(sys.argv[1]))
