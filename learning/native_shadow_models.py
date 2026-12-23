"""Paired CPU and circuit-simulation controls, trained only on previously available labels."""
import json
import math
import time
from contextlib import closing
import sqlite3

import numpy as np


def quantum_features(x):
    # RY(a) x RY(b), CNOT(0,1). The three expectations are Z0, Z1, Z0Z1.
    generator=np.random.default_rng(413)
    weights=generator.normal(size=(x.shape[1],8))
    angles=x@weights+generator.uniform(-np.pi,np.pi,size=8)
    a,b=np.cos(angles[:,::2]),np.cos(angles[:,1::2])
    return np.column_stack((a,a*b,b))


def predict(train,y,test):
    scale=np.maximum(np.std(train,axis=0),1e-8)
    x=np.clip((train-train.mean(axis=0))/scale,-4,4)
    t=np.clip((test-train.mean(axis=0))/scale,-4,4)
    def ridge(a,b):
        a=np.column_stack((np.ones(len(a)),a))
        b=np.column_stack((np.ones(len(b)),b))
        reg=np.eye(a.shape[1]);reg[0,0]=0
        return b@np.linalg.solve(a.T@a+reg,a.T@y)
    rng=np.random.default_rng(414)
    w=rng.normal(size=(x.shape[1],12));offset=rng.uniform(-np.pi,np.pi,size=12)
    # Product-state fidelity kernel. Deliberately paired with classical RBF using
    # the same temporal landmarks and number of columns.
    landmarks=x[np.linspace(0,len(x)-1,min(len(x),12),dtype=int)]
    def kernels(a):
        diff=a[:,None,:]-landmarks[None,:,:]
        return np.exp(-np.mean(diff**2,axis=2)),np.prod(np.cos(diff/2)**2,axis=2)
    r,k=kernels(x);rt,kt=kernels(t)
    from learning.native_shadow_circuits import fit_variational
    return dict(zero=np.zeros(len(t)),variational_readout_cpu=fit_variational(x,y,t),mean=np.repeat(y.mean(),len(t)),ridge=ridge(x,t),
                random_fourier=ridge(np.cos(x@w+offset),np.cos(t@w+offset)),
                circuit_features_cpu=ridge(quantum_features(x),quantum_features(t)),
                rbf=ridge(r,rt),fidelity_kernel_cpu=ridge(k,kt))


def walk_forward(rows, *, binary=False):
    # Rows are (decision timestamp, outcome received timestamp, features, target).
    rows=sorted(rows,key=lambda r:r[0])
    errors={};folds=0;n=0
    for start in range(40,len(rows),20):
        test=rows[start:start+20]
        train=[r for r in rows[:start] if r[1]<test[0][0]][-500:]
        if len(train)<32:
            continue
        forecasts=predict(np.array([r[2] for r in train]),np.array([r[3] for r in train]),
                          np.array([r[2] for r in test]))
        actual=np.array([r[3] for r in test])
        for method,values in forecasts.items():
            errors[method]=errors.get(method,0)+float(np.sum((np.clip(values,0,1)-actual)**2 if binary else abs(values-actual)))
        folds+=1;n+=len(test)
    return dict(folds=folds,test_samples=n,physical=False,**{"brier" if binary else "mae":{m:v/n for m,v in errors.items()}})


def historical(directory):
    path=directory/"forward-model-native-v94.sqlite3"
    rows=[]
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        for frozen,received,raw,out in db.execute("""SELECT p.frozen,o.received,p.payload,o.payload
            FROM predictions p JOIN outcomes o USING(trial,slot) ORDER BY p.frozen"""):
            p=json.loads(raw);o=json.loads(out);e=p["evidence"];book=e["quote"]
            if not (p["trained_through"]<=frozen<received and e.get("reference") in ("USD","USDT")):
                continue
            sizes=book["ask_size"]+book["bid_size"]
            if sizes<=0 or max(book["observed_at"],book["bid_at"],book["ask_at"])>frozen:
                continue
            x=[book["ask"]/book["bid"]-1,(book["bid_size"]-book["ask_size"])/sizes,
               p["candidates"]["ridge"]["predicted_return"],p["candidates"]["hybrid"]["predicted_return"]]
            rows.append((frozen,received,x,o["market_return"]))
    return dict(target="observed market return, not P&L",available=len(rows),**walk_forward(rows))


def execution(db,epoch):
    raw=db.execute("""SELECT o.decided,l.measured,o.features,o.side,o.probe_qty,o.price,l.slippage_bps,l.feasible
        FROM observations o JOIN labels l USING(epoch,cycle,market,side)
        WHERE o.epoch=? ORDER BY o.decided DESC LIMIT 1000""",(epoch,))
    slip_rows=[];fill_rows=[]
    for at,labeled,vector,side,q,price,slip,feasible in raw:
        x=json.loads(vector)+[float(side=="buy"),math.log1p(float(q)*float(price))]
        fill_rows.append((at,labeled,x,feasible))
        if slip is not None:
            slip_rows.append((at,labeled,x,slip))
    base=[(at,known,x[:6]+x[9:],y) for at,known,x,y in fill_rows]
    paired={"classical":[],"simulated":[],"hardware":[]}
    joined=db.execute("""SELECT o.decided,l.measured,o.features,p.simulated,p.measured,l.slippage_bps
        FROM observations o JOIN labels l USING(epoch,cycle,market,side)
        JOIN hardware h ON h.hash=o.physical_hash JOIN projections p USING(hash)
        WHERE o.epoch=? AND h.accepted=1 AND h.received<=o.decided AND o.decided<h.expires
        AND l.feasible=1 AND l.slippage_bps IS NOT NULL ORDER BY o.decided DESC LIMIT 1000""",(epoch,))
    for at,known,raw,ideal,observed,target in joined:
        base_vector=json.loads(raw)
        for key,extra in (("classical",[]),("simulated",json.loads(ideal)),("hardware",json.loads(observed))):
            paired[key].append((at,known,base_vector+extra,target))
    matched={key:dict(n=len(subset),validation=walk_forward(subset)) for key,subset in paired.items()}
    live=db.execute("""SELECT count(*),avg((f.probability-l.feasible)*(f.probability-l.feasible))
        FROM forecasts f JOIN labels l USING(epoch,cycle,market,side) WHERE f.epoch=? AND f.frozen<l.measured""",(epoch,)).fetchone()
    cohorts={}
    for source,n,labeled,failed,expired in db.execute("""SELECT o.probe_source,count(*),
        count(l.measured),sum(CASE WHEN l.feasible=0 THEN 1 ELSE 0 END),
        sum(CASE WHEN l.measured IS NULL AND o.decided+60<? THEN 1 ELSE 0 END)
        FROM observations o LEFT JOIN labels l USING(epoch,cycle,market,side)
        WHERE o.epoch=? GROUP BY o.probe_source""",(time.time(),epoch)):
        cohorts[source]=dict(observations=n,labeled=labeled,insufficient_visible_depth=failed,
            no_qualifying_followup=expired,pending=n-labeled-expired)
    sizing=dict(db.execute("SELECT reason,count(*) FROM sizing_outcomes WHERE epoch=? GROUP BY reason",(epoch,)))
    actual=db.execute("""SELECT count(*),sum(l.feasible),avg((f.probability-l.feasible)*(f.probability-l.feasible))
        FROM forecasts f JOIN labels l USING(epoch,cycle,market,side) JOIN observations o USING(epoch,cycle,market,side)
        WHERE f.epoch=? AND o.probe_source IN ('model_requested_quantity','proposed_quantity')
        AND f.frozen<l.measured""",(epoch,)).fetchone()
    return dict(cohorts=cohorts,sizing_outcomes=sizing,requested_size_forecasts=dict(scored=actual[0],
                positive=actual[1],brier=actual[2],always_feasible_brier=(1-actual[1]/actual[0] if actual[0] else None)),
                prospective=dict(scored=live[0],brier=live[1]),paired_physical_inputs=matched,available=len(fill_rows),without_reservoir=walk_forward(base,binary=True),public_depth_feasibility=walk_forward(fill_rows,binary=True),
                conditional_slippage_bps=walk_forward(slip_rows))


def tail_study(directory):
    from collections import defaultdict
    from learning.native_shadow_circuits import joint_tail
    books=defaultdict(dict)
    path=directory/"forward-model-native-v94.sqlite3"
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        for market,slot,frozen,received,payload in db.execute("""SELECT t.symbol,o.slot,p.frozen,o.received,o.payload
            FROM outcomes o JOIN trials t ON t.id=o.trial JOIN predictions p USING(trial,slot)
            WHERE p.frozen<o.received ORDER BY o.received"""):
            books[market].setdefault(slot,(frozen,received,json.loads(payload)["market_return"]))
    # Preselect pairs deterministically, without ranking on future outcomes.
    from itertools import combinations
    results=[]
    for a,b in combinations(sorted(books),2):
        slots=sorted(books[a].keys() & books[b].keys())
        if len(slots)<50:continue
        cut=len(slots)*2//3
        first=min(books[m][slots[cut]][0] for m in (a,b))
        train=[[books[a][k][2],books[b][k][2]] for k in slots[:cut]
               if max(books[a][k][1],books[b][k][1])<first]
        if len(train)<32:continue
        test=[[books[a][k][2],books[b][k][2]] for k in slots[cut:]]
        results.append(dict(markets=[a,b],train=len(train),**joint_tail(np.array(train),np.array(test))))
    return dict(eligible_pairs=len(results),results=results,physical=False)


def fit_depth(db,epoch,now):
    rows=db.execute("""SELECT o.features,o.side,o.probe_qty,o.price,l.feasible,l.measured FROM observations o
        JOIN labels l USING(epoch,cycle,market,side) WHERE o.epoch=? AND l.measured<? AND o.probe_source NOT LIKE 'standard_probe_%'
        ORDER BY l.measured DESC LIMIT 500""",(epoch,now)).fetchall()
    if len(rows)<32 or len({r[4] for r in rows})<2:return None
    x=np.array([json.loads(r[0])+[float(r[1]=="buy"),math.log1p(float(r[2])*float(r[3]))] for r in rows])
    y=np.array([r[4] for r in rows])
    mean=x.mean(axis=0);scale=np.maximum(x.std(axis=0),1e-8)
    z=np.clip((x-mean)/scale,-4,4)
    weights=np.linalg.solve(z.T@z+np.eye(z.shape[1]),z.T@(y-y.mean()))
    return mean,scale,weights,y.mean(),len(y),max(r[5] for r in rows)


def freeze_depth(db,epoch,cycle,market,model,now):
    mean,scale,weights,intercept,n,through=model
    if through>=now:return
    for side,raw,q,price,decided in db.execute("""SELECT side,features,probe_qty,price,decided
        FROM observations WHERE epoch=? AND cycle=? AND market=? AND probe_source NOT LIKE 'standard_probe_%'""",(epoch,cycle,market)):
        if not through<decided<=now<decided+15:continue
        x=np.array(json.loads(raw)+[float(side=="buy"),math.log1p(float(q)*float(price))])
        probability=float(np.clip(intercept+np.clip((x-mean)/scale,-4,4)@weights,0,1))
        db.execute("INSERT OR IGNORE INTO forecasts VALUES(?,?,?,?,?,?,?,?)",
                   (epoch,cycle,market,side,now,through,n,probability))
