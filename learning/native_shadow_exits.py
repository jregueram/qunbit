"""Read-only exit replay, per inventory receipt and in USD."""
from collections import defaultdict
from contextlib import closing
import sqlite3

import numpy as np
from learning.native_shadow_models import predict


def review(directory,market):
    path=directory/"paper_v2.sqlite3"
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        episodes=[dict(zip(("receipt","basis_usd","peak_profit_usd","last_profit_usd","observed",
                            "triggered","trigger_profit_usd"),row))
                  for row in db.execute("""SELECT receipt,basis_usd,peak_profit_usd,last_profit_usd,checked,
                      triggered,trigger_profit_usd FROM native_exit_study WHERE market=? ORDER BY checked""",(market,))]
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='native_exit_marks'").fetchone():
            marks=[]
        else:
            marks=db.execute("""SELECT m.receipt,m.checked,m.basis_usd,m.profit_usd,m.peak_usd
                FROM native_exit_marks m JOIN native_exit_study s USING(receipt)
                WHERE s.market=? ORDER BY m.checked""",(market,)).fetchall()
        from learning.native_exit_variants import variants
        strategies=variants(db,market) if marks else []
    return dict(market=market,episodes=episodes,comparison=paired(marks),exit_variants=strategies)


def paired(marks):
    groups=defaultdict(list)
    for receipt,t,basis,profit,peak in marks:
        groups[receipt].append((t,float(basis),float(profit),float(peak)))
    samples=[]
    paths=[]
    for group in groups.values():
        end=0;last=0.
        path=[]
        for i,(t,basis,profit,peak) in enumerate(group):
            if t<last:continue
            end=max(i+1,end)
            while end<len(group) and group[end][0]<t+300:end+=1
            if end==len(group):break
            mat,_,future,_=group[end]
            if mat>t+360:continue
            x=[profit/basis,peak/basis,(peak-profit)/basis]
            samples.append((t,mat,x,(future-profit)/basis))
            path.append(samples[-1])
            last=mat
        paths.append(path)
    samples.sort()
    totals=defaultdict(float);count=0
    for i in range(max(0,len(samples)-64),len(samples)):
        t,mat,x,change=samples[i]
        past=[r for r in samples[:i] if r[1]<t][-300:]
        if len(past)<32:continue
        model=predict(np.array([r[2] for r in past]),np.array([r[3] for r in past]),np.array([x]))
        actions={"hold":True,"close":False,"giveback":not (x[1]>=.02 and 0<x[0]<=x[1]/2),
                 "ridge":model["ridge"][0]>0,"circuit_features_cpu":model["circuit_features_cpu"][0]>0}
        for name,hold in actions.items():totals[name]+=change if hold else 0
        count+=1
    episodes=sorted((a,b) for path in paths for a,b in zip(path,path[1:]) if a[1]==b[0])
    stop_test=[]
    for i in range(max(0,len(episodes)-16),len(episodes)):
        current,following=episodes[i]
        history=[pair for pair in episodes[:i] if pair[1][1]<current[0]][-200:]
        if len(history)<32:continue
        # Fitted backward induction: two holding steps, terminal liquidation.
        next_x=np.array([b[2] for a,b in history])
        rewards=np.array([b[3] for a,b in history])
        # Each training continuation is out of sample in chronological order.
        first_x=[];first_y=[]
        for j in range(16,len(history),16):
            block=history[j:j+16]
            allowed=[k for k in range(j) if history[k][1][1]<min(a[0] for a,b in block)]
            if len(allowed)<12:continue
            val=predict(next_x[allowed],rewards[allowed],np.array([b[2] for a,b in block]))["circuit_features_cpu"]
            for (a,b),v in zip(block,val):
                first_x.append(a[2]);first_y.append(a[3]+max(0.,v))
        if not first_x:continue
        hold=predict(np.array(first_x),np.array(first_y),np.array([current[2]]))["circuit_features_cpu"][0]>0
        continue_next=predict(next_x,rewards,np.array([following[2]]))["circuit_features_cpu"][0]>0
        stop_test.append((current[3]+(following[3] if continue_next else 0.)) if hold else 0.)
    return dict(two_step_stopping=dict(tested=len(stop_test),mean_increment_over_close_fraction=
                sum(stop_test)/len(stop_test) if stop_test else None),
                horizon_s=300,matched_intervals=len(samples),tested_intervals=count,
                mean_increment_over_close_fraction={k:v/count for k,v in totals.items()},physical=False)
