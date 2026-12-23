"""Prospective native paper entry filters. No orders, no exit changes, no disk policy import."""
from collections import defaultdict
from contextlib import closing
from decimal import Decimal as D
import json
import math
from pathlib import Path
from statistics import fmean
from paper_trading.native_cutover_preflight import fingerprint

VERSION='paper-combinations-1'
DAY=86400
DAYS=20
NAMES=('trend','breakout','pullback','majority')
# Only the station thread publishes a decision. Readers never accept a JSON file as authority.
_live={}


def ballot(prices):
    if len(prices)!=32 or not all(type(v) in (int,float) and math.isfinite(v) and v>0 for v in prices):
        return {}
    fast=fmean(prices[-6:])
    slow=fmean(prices[-24:])
    momentum=prices[-1]>prices[-13]
    trend=fast>slow and momentum
    breakout=prices[-1]>max(prices[-21:-1]) and fast>slow
    pullback=slow<prices[-1]<fast and prices[-1]>prices[-2]
    majority=sum((fast>slow,momentum,prices[-1]>fast,prices[-1]>prices[-25]))>=3
    return dict(trend=trend,breakout=breakout,pullback=pullback,majority=majority)


def consult(root,epoch,series,now):
    closes=[float(bar[1]) for bar in series[-32:]]
    votes=ballot(closes)
    if not votes:return None
    live=_live.get((Path(root).resolve(),epoch))
    record=dict(version=VERSION,closes=closes,votes=votes,at=now,active=None,wait=False)
    if live and live['at']<=now<min(live['at']+90,live['until']):
        name=live['name']
        record.update(active=name,wait=not votes[name],study_sha=live['sha'],until=live['until'])
    return record


def series_from_ledger(p,q,epoch):
    """Reconcile automatic crypto cash flows, including FX, additions and partial exits."""
    current={}
    completed=[]
    for request,raw,sha,decision_hash in p.execute("""
        SELECT f.request_id,f.receipt,f.digest,l.decision_sha
        FROM native_order_fills f JOIN native_order_lifecycle l USING(ticket_id,request_id)
        WHERE json_extract(f.receipt,'$.epoch_sha256')=? ORDER BY f.rowid""",(epoch,)):
        r=json.loads(raw)
        f=r['fill']
        if f['venue'] not in ('gate','mexc','kraken'):continue
        if fingerprint(r)!=sha or r['request_id']!=request:
            raise ValueError('receipt')
        market=f['market']
        buy=f['side']=='buy'
        if market not in current:
            if not buy:raise ValueError('orphan exit')
            current[market]=dict(start=r['at'],qty=D(0),inflow=D(0),outflow=D(0),votes=None,manual=False)
            if r.get('origin')!='manual':
                row=q.execute("SELECT body FROM decisions WHERE id=?",(request,)).fetchone()
                if not row:raise ValueError('missing decision')
                d=json.loads(row[0])
                if (fingerprint(d)!=decision_hash or d['action']!='pass' or d['market']!=market
                        or d.get('native_authorization',{}).get('intent_sha256')!=r['intent_sha256']):
                    raise ValueError('unbound decision')
                forecast=d.get('evidence',{}).get('native_forecast') or {}
                study=forecast.get('entry_study') or {}
                if study.get('version')==VERSION:
                    votes=ballot(study['closes'])
                    if not votes or votes!=study['votes'] or study['at']>d['at'] or d['at']>r['at']:
                        raise ValueError('signal mismatch')
                    current[market]['votes']=votes
        s=current[market]
        s['manual'] |= r.get('origin')=='manual'
        delta=D(f['quantity'])
        if f['currency']=='USD':
            value=D(f['gross'])+(D(f['fee']) if buy else -D(f['fee']))
        elif r.get('usd_conversion'):
            value=D(r['usd_conversion']['delta_usd'])*(-1 if buy else 1)
        else:
            s['manual']=True
            value=D(1)
        if value<=0 or delta<=0:raise ValueError('cash flow')
        s['qty']+=delta if buy else -delta
        s['outflow' if buy else 'inflow']+=value
        if s['qty']<0:raise ValueError('negative position')
        if s['qty']==0:
            if s['votes'] and not s['manual']:
                net=s['inflow']-s['outflow']
                completed.append(dict(start=s['start'],end=r['at'],votes=s['votes'],market=market,
                    net=float(net),stress=float(net-D('.005')*(s['inflow']+s['outflow']))))
            del current[market]
    return completed,current


def one_sided(days):
    # Positive-day sign diagnostic, ignoring ties. Not a proof of independent observations.
    n=sum(abs(x)>1e-8 for x in days)
    k=sum(x>1e-8 for x in days)
    return sum(math.comb(n,i) for i in range(k,n+1))/(2**n)


def score(records,rule):
    kept=defaultdict(float)
    diff=defaultdict(float)
    n=0
    for row in records:
        day=int(row['end']//DAY)
        if row['votes'][rule]:
            kept[day]+=row['stress']
            n+=1
        else:diff[day]-=row['stress']
    return dict(kept=n,skipped=len(records)-n,net=sum(r['net'] for r in records if r['votes'][rule]),
        baseline=sum(r['net'] for r in records),stress=sum(kept.values()),avoided=sum(diff.values()),
        improvement=sum(r['net']*-1 for r in records if not r['votes'][rule]),
        ex_best=sum(kept.values())-max(kept.values(),default=0),
        sign_net=one_sided(kept.values()),sign_diff=one_sided(diff.values()))


def eligible(s):
    return (s['kept']>=10 and s['skipped']>=5 and s['net']>0 and s['improvement']>0 and
            s['stress']>0 and s['avoided']>0 and s['ex_best']>0)


def select(records,now):
    # Split by fully closed UTC days. No validation entry can predate selection.
    limit=int(now//DAY)
    lower=0
    attempt=1
    result=dict(version=VERSION,closed=len(records),state='collecting',required=2*DAYS)
    while True:
        rows=[x for x in records if lower<=x['start']<=x['end']<limit*DAY]
        days=sorted({int(r['end']//DAY) for r in rows})
        result.update(block=attempt,training_days=min(DAYS,len(days)),validation_days=0)
        if len(days)<DAYS:return result
        split=(days[DAYS-1]+1)*DAY
        training=[r for r in rows if r['end']<split]
        scores={k:score(training,k) for k in NAMES}
        winner=max((k for k in NAMES if eligible(scores[k])),key=lambda k:scores[k]['stress'],default=None)
        valid=[r for r in rows if r['start']>=split]
        dates=sorted({int(r['end']//DAY) for r in valid})
        result.update(train=scores,nominee=winner,validation_days=min(DAYS,len(dates)))
        if len(dates)<DAYS:return result
        stop=(dates[DAYS-1]+1)*DAY
        control=[r for r in valid if r['end']<stop]
        test=score(control,winner) if winner else None
        alpha=.05/(2*attempt*(attempt+1))
        approved=bool(test and eligible(test) and max(test['sign_net'],test['sign_diff'])<=alpha)
        until=stop+7*DAY
        result['last_test']=dict(winner=winner,scores=test,cutoff=stop,approved=approved,threshold=alpha)
        if approved and now<until:
            follow=[r for r in records if r['start']>=stop and r['end']<=now]
            balance=0.
            for i,r in enumerate(follow,1):
                balance+=r['net']
                if balance<=-5 or (i>=3 and balance<=0):
                    return dict(result,state='suspended')
            return dict(result,state='active',name=winner,until=until,since=stop)
        lower=until if approved else stop
        attempt+=1
        result.pop('train',None)
        result.pop('nominee',None)


def refresh(root,epoch,now):
    from backend.station import read
    key=(Path(root).resolve(),epoch)
    with closing(read(root,'paper_v2.sqlite3')) as p,closing(read(root,'qwen-final.sqlite3')) as q:
        records,positions=series_from_ledger(p,q,epoch)
    result=select(records,now)
    if result['state']=='active':
        _live[key]=dict(at=now,name=result['name'],until=result['until'],sha=fingerprint(result))
    else:
        _live.pop(key,None)
    return result
