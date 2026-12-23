"""Frozen long/cash experiment. Independent from authorized orders and execution books."""
from pathlib import Path
import hashlib,json
import numpy as np
from scripts.strategy_archive import ROOT,load,utc,date,DAY,SYMBOLS
from scripts.strategy_validation import smooth,window,latch

PROTOCOL="e2c4737a5e8c232137be9677c6440425aff399e7c6417be61a1999e657f38096"
RULES=("Tendencia 10/50 + 60","Ruptura 55/20 + 200","Voto 50/200/90","EMA + volatilidad",
       "Rotacion 90/200","Consenso 100/200 + 90/30")
BASKET="Mantener"
CASH="Efectivo"

def lag(x,n):
    y=np.full(x.shape,np.nan)
    y[n:]=x[:-n]
    return y

def rules(close,stamps):
    x=np.asarray(close,float)
    ma={n:window(x,n) for n in [10,50,100,200]}
    vol=window(x/lag(x,1)-1,20,np.std)
    ret=x/lag(x,90)-1
    positive=ret>0
    high=x>ma[200]
    lead=np.zeros_like(positive)
    for i,t in enumerate(stamps):
        if (t-utc("2018-01-01"))%(28*DAY)==0 and i>=199:
            j=int(np.argmax(ret[i]))
            lead[i,j]=positive[i,j] and high[i,j]
        elif i:lead[i]=lead[i-1]
    values=[
        (ma[10]>ma[50])&(x>lag(x,60)),
        latch(high&(x>window(lag(x,1),55,np.max)),x<window(lag(x,1),20,np.min)),
        (high.astype(int)+(ma[50]>ma[200])+positive)>=2,
        (smooth(x,12)>smooth(x,26))&(x>ma[100])&(vol<window(vol,60)),
        lead,
        latch(high&(x>ma[100])&positive,(x<ma[100])&(x<lag(x,30)))]
    return {**dict(zip(RULES,values)),BASKET:np.ones_like(high),CASH:np.zeros_like(high)}

def book():
    return dict(cash=[20.,20.],qty=[0.,0.],fees=0.,entries=0,exits=0,peak=100.,dd=0.,nav=100.)

def trade(b,prices,wants,cost):
    cash,qty=b['cash'],b['qty']
    equity=60+sum(cash)+sum(u*p for u,p in zip(qty,prices))
    for j,px in enumerate(prices):
        if not wants[j] and qty[j]>0:
            gross=qty[j]*px
            cash[j]+=gross*(1-cost)
            qty[j]=0.
            b['fees']+=gross*cost
            b['exits']+=1
        elif wants[j] and qty[j]==0:
            debit=min(cash[j],.20*equity)
            qty[j]=debit/(px*(1+cost))
            cash[j]-=debit
            b['fees']+=qty[j]*px*cost
            b['entries']+=1
    b['nav']=60+sum(cash)+sum(u*p for u,p in zip(qty,prices))
    b['peak']=max(b['nav'],b['peak'])
    b['dd']=min(b['dd'],100*(b['nav']/b['peak']-1))

def simulate(o,h,a,b,cost):
    assert 2<=a<b<len(o)
    account=book()
    for i in range(a,b):
        trade(account,o[i],h[i-2],cost)
    trade(account,o[b],(False,False),cost)
    return dict(net=round(float(account['nav']-100),5),dd=round(float(account['dd']),5),
                fees=round(float(account['fees']),5),entries=account['entries'])

def matrix(data):
    rows=np.asarray(data,float).transpose(1,0,2)
    t=rows[:,:,0]
    if not (np.all(t==t[:,:1]) and np.all(np.diff(t[:,0])==DAY) and
            np.isfinite(rows).all() and (rows[:,:,1:3]>0).all() and rows.shape[1]==2):
        raise ValueError('Nonconcurrent or invalid bars')
    return t[:,0].astype(int),rows[:,:,1],rows[:,:,2]

def segment(data,start,end):
    t,o,x=matrix(data)
    a,b=list(t).index(utc(start)),list(t).index(utc(end))
    signals=rules(x,t)
    return {key:{k:simulate(o,h,a,b,cost) for k,h in signals.items()} for key,cost in [('base',.009),('stress',.014)]}

def choose(train,val):
    scores={}
    for k in RULES:
        a,c=train['stress'][k],val['stress'][k]
        net=(100+a['net'])*(100+c['net'])/100-100
        dd=max(abs(a['dd']),abs(c['dd']))
        if net>0 and a['entries']>=6 and dd<25 and c['net']>val['stress'][BASKET]['net'] and c['net']>=-12:
            scores[k]=net/max(dd,1.)
    return max(scores,key=scores.get,default=CASH),scores

def qualify(k,holdout):
    def ratio(row):return row['net']/max(abs(row['dd']),1.)
    row=holdout['stress'][k]
    return k in RULES and row['net']>0 and row['entries']>=4 and row['dd']>-25 and ratio(row)>ratio(holdout['stress'][BASKET])

def recent():
    records=[]
    for asset in ['XBT','ETH']:
        rows=json.loads((ROOT.parent/(asset+'-1440.json')).read_text())['rows']
        records.append([[int(x[0]),float(x[1]),float(x[4])] for x in rows])
    return records

def study():
    if hashlib.sha256(Path(__file__).with_name('strategy_protocol_v1.md').read_bytes()).hexdigest()!=PROTOCOL:
        raise ValueError("Protocol changed")
    data,inputs=load('Bitstamp')
    train=segment(data,'2019-01-01','2022-01-01')
    val=segment(data,'2022-01-01','2023-01-01')
    pick,scores=choose(train,val)
    other,more=load('Coinbase')
    h1=segment(data,'2023-01-01','2024-12-31')
    h2=segment(other,'2023-01-01','2024-12-31')
    check=recent()
    start=date(check[0][202][0])
    end=date(check[0][-1][0])
    diagnostic=segment(check,start,end)
    return dict(protocol=PROTOCOL,selected=pick,scores=scores,train=train,validation=val,
        historical_gate=qualify(pick,h1) and qualify(pick,h2),Bitstamp=h1,Coinbase=h2,
        recent=diagnostic,recent_dates=[start,end],inputs=inputs+more)
if __name__=='__main__':
    result=study()
    file=ROOT/'study.json'
    if file.exists():raise FileExistsError('Keep the original study')
    file.write_text(json.dumps(result,indent=2))
    print(result['selected'],result['scores'],result['historical_gate'])
    for key in ('train','validation','Bitstamp','Coinbase','recent'):
        rows=result[key]['stress']
        print(key,rows[result['selected']],rows[BASKET])
