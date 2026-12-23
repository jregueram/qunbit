"""Retrospective walk-forward with eight declared long/CHF rules; no order-path writes."""
import argparse
from collections import Counter,defaultdict
from contextlib import closing
from decimal import Decimal
from hashlib import sha256
from itertools import combinations
import json
import math
from pathlib import Path
import sqlite3
from statistics import fmean
import time
from datetime import datetime,timezone

from engines.quantum.expansion_europe_geometry import graph_case,independent_reference,validate_independent
from engines.quantum.expansion_europe_ising import prepare_ising
from paper_trading.v2_market import Book,OHLC_SOURCE,PAIRS,SCALE
from paper_trading.v2_sizing import amount,SLIPPAGE

SYMBOLS=("BTC","ETH","EUR","USD")
STEP=300
PROTOCOL="kraken-four-chf-momentum-reversal-3bars-v1"
FIELDS=("bid","ask","bid_size","ask_size","bid_at","ask_at","received_at")
RULES=[s+"."+v for s in SYMBOLS for v in ("momentum3","reversal3")]


def canonical(value):
    return json.dumps(value,ensure_ascii=True,allow_nan=False,separators=(",",":"),sort_keys=True).encode("ascii")


def fingerprint(value):
    return sha256(canonical(value)).hexdigest()


def _book(value):
    return Book(*(Decimal(value[k]) for k in FIELDS[:4]),*(value[k] for k in FIELDS[4:]))


def freeze(database,through):
    """Preserve public observations before short-lived market-book history rotates away."""
    if not 0<through<=time.time() or through%STEP:
        raise ValueError("Se requiere un corte UTC de vela completada")
    start=through-3*86400
    with closing(sqlite3.connect(Path(database).resolve().as_uri()+"?mode=ro",uri=True,timeout=4)) as db:
        db.execute("BEGIN")
        candles=[list(r) for r in db.execute("""SELECT asset,closed_at,price,known_at FROM strategy_bars
            WHERE source=? AND closed_at BETWEEN ? AND ? AND known_at BETWEEN closed_at AND ?
            ORDER BY closed_at,asset""",(OHLC_SOURCE,start,through,through)) if r[0] in SYMBOLS]
        books={}
        for at,raw in db.execute("""SELECT at,books FROM cycles WHERE at BETWEEN ? AND ?
                AND source LIKE 'Kraken%' AND (at-cast(at/300 AS integer)*300)<=15 ORDER BY at,id""",(start,through)):
            t=int(at//STEP)*STEP
            if str(t) in books:continue
            sample=json.loads(raw)
            try:
                clean={s:{k:sample[s][k] for k in FIELDS} for s in SYMBOLS}
                if any(not _book(clean[s]).current(at) for s in SYMBOLS):continue
                if any(not t-60<=clean[s]["received_at"]<=at for s in SYMBOLS):continue
            except (KeyError,TypeError,ValueError):
                continue
            books[str(t)]=dict(at=at,books=clean)
    return dict(protocol=PROTOCOL,source=OHLC_SOURCE,through=through,window_start=start,
                symbols=list(SYMBOLS),candles=candles,books=books)


def save_once(path,value):
    raw=canonical(value)
    path.parent.mkdir(parents=True,exist_ok=True)
    if path.exists():
        if path.read_bytes()!=raw:raise FileExistsError("Ya hay otra instantánea en ese nombre")
        return
    with path.open("xb") as out:out.write(raw)


def observations(data):
    bars=defaultdict(dict)
    for sym,t,p,known in data["candles"]:
        if sym not in SYMBOLS or type(t) is not int or not t<=known<=data["through"]:
            raise ValueError("Vela fuera del acuerdo temporal")
        if sym in bars[t]:raise ValueError("Vela duplicada")
        price=float(p)
        if not math.isfinite(price) or price<=0:raise ValueError("Precio no finito")
        bars[t][sym]=(price,known)
    rows=[]
    exclusions=Counter()
    for t in sorted(bars):
        if t+2*STEP>data['through']:continue
        # Signal cutoff is immediately before the next boundary; next full return is (t+300,t+600].
        times=[t-i*STEP for i in range(4)]
        if any(any(s not in bars.get(k,{}) for s in SYMBOLS) for k in [*times,t+STEP,t+2*STEP]):
            exclusions["missing_observation"]+=1;continue
        if any(bars[k][s][1]>=t+STEP for k in times for s in SYMBOLS):
            exclusions["input_reported_after_entry_deadline"]+=1;continue
        active=[];returns=[]
        for s in SYMBOLS:
            signal=bars[t][s][0]/bars[t-3*STEP][s][0]-1
            active.extend([signal>0,signal<0])
            change=10000*(bars[t+2*STEP][s][0]/bars[t+STEP][s][0]-1)
            returns.extend([change if signal>0 else 0.,change if signal<0 else 0.])
        outcome_known=max(bars[k][s][1] for k in (t+STEP,t+2*STEP) for s in SYMBOLS)
        rows.append(dict(entry=t+STEP,exit=t+2*STEP,known=outcome_known,active=active,returns=returns))
    return rows,dict(exclusions)


def technical(train):
    from engines.quantum.expansion_photonic_problems import select_three
    if len(train)<24:raise ValueError("Se necesitan al menos 24 observaciones de entrenamiento")
    series=[[r["returns"][i] for r in train] for i in range(8)]
    linear=[-round(fmean(x),8) for x in series]
    pairs=[];edges=[];details=[]
    for i,j in combinations(range(8),2):
        loss=fmean(min(max(-a,0),max(-b,0)) for a,b in zip(series[i],series[j]))
        pairs.append([i,j,round(.5*loss,8)])
        both=sum(a<0 and b<0 for a,b in zip(series[i],series[j]))
        either=sum(a<0 or b<0 for a,b in zip(series[i],series[j]))
        ratio=both/either if either else 0.
        # Jaccard co-loss threshold fixed at 1/4; no tuning against test results.
        if either>=12 and ratio>=.25:edges.append([i,j])
        details.append(dict(i=i,j=j,co_loss=both,any_loss=either,jaccard=round(ratio,5)))
    case=dict(linear=linear,pairs=pairs,cardinality=3)
    prepared=select_three(case);ising=prepare_ising(case)
    all_three=list(combinations(range(8),3))
    ranked=sorted((sum(linear[i] for i in sel)+sum(v for i,j,v in pairs if i in sel and j in sel),sel)
                  for sel in all_three)
    selected=list(ranked[0][1])
    if selected not in prepared["reference"]["solutions"] or not math.isclose(ranked[0][0],ising["reference"]["optimum"],abs_tol=1e-8):
        raise ValueError("Las tres referencias de optimización no coinciden")
    indep=independent_reference(8,edges)
    triples=[(e,sel) for e,sel in ranked if validate_independent(sel,edges)]
    graph=dict(labels=[f"s{i}" for i in range(8)],edges=edges)
    try:
        arrangement=graph_case(graph)
        geometry=dict(exact=True,positions_um=arrangement["positions_um"],min_distance_um=arrangement['closest_pair_um'],
                      radius_um=arrangement['interaction_radius_um'],original_edges=edges)
    except ValueError:
        geometry=dict(exact=False,reason="No exact register found in the bounded grid/ring search",original_edges=edges)
    return dict(bqm=case,case_sha256=prepared["payload"]["case_sha256"],exact_combinations=56,
                optimum=ranked[0][0],ising_residual=ising["checks"]["max_energy_residual"],selected=selected,
                without_pair_penalty=sorted(sorted(range(8),key=lambda i:(linear[i],i))[:3]),
                minimum_loss_graph=indep,independent_triples=len(triples),independent_selected=list(triples[0][1]) if triples else None,
                geometry=geometry,pairwise_losses=details)


def allocation(row,selected):
    weight=1/len(selected)
    allocated=[0.]*4
    for i in selected:
        if row['active'][i]:allocated[i//2]+=weight
    return allocated


def metrics(rows,selected):
    pnl=[fmean(r["returns"][i] for i in selected) for r in rows]
    weights=[allocation(r,selected) for r in rows]
    equity=peak=1.
    drawdown=0.
    turnover=[];prior=None;previous_exit=None
    for row,value,w in zip(rows,pnl,weights):
        equity*=1+value/10000;peak=max(peak,equity);drawdown=max(drawdown,1-equity/peak)
        if previous_exit==row["entry"]:
            turnover.append(sum(abs(a-b) for a,b in zip(prior,w)))
        prior=w;previous_exit=row["exit"]
    return dict(windows=len(rows),gross_mean_bp=round(fmean(pnl),4),gross_cumulative_pct=round(100*(equity-1),5),
                gross_max_drawdown_pct=round(100*drawdown,5),
                mean_invested_fraction=round(fmean(sum(w) for w in weights),5),
                mean_herfindahl_including_chf=round(fmean(sum(v*v for v in w)+(1-sum(w))**2 for w in weights),5),
                simultaneous_loss_windows=sum(sum(r["returns"][i]<0 for i in selected)>=2 for r in rows),
                mean_simultaneous_loss_pair_fraction=round(fmean(
                    sum(r["returns"][i]<0 and r["returns"][j]<0 for i,j in combinations(selected,2))
                    / math.comb(len(selected),2) for r in rows),5),
                adjacent_turnover_pairs=len(turnover),mean_adjacent_turnover=round(fmean(turnover),5) if turnover else None)


def paired_execution(data,rows,picks):
    # Independent fixed-capital round trips per window. Every alternative must be executable.
    # Allocations staying in CHF create no fill. Identical strategies on one asset aggregate before rounding.
    cash=3000
    available=0;depth_misses=0
    net=Counter();fee=Counter();gross=Counter();ins=Counter();book_examples=[]
    for row in rows:
        entry=data["books"].get(str(row["entry"]));exit_=data["books"].get(str(row["exit"]))
        if not entry or not exit_:continue
        available+=1
        trial={}
        for name,selected in picks.items():
            result=charge=before=0;fills=0
            for i,w in enumerate(allocation(row,selected)):
                if not w:continue
                sym=SYMBOLS[i];buy=_book(entry["books"][sym]);sell=_book(exit_["books"][sym])
                budget=math.floor(cash*w+.0000001)
                qty=int(Decimal(budget)*SCALE / (100*buy.ask*(1+SLIPPAGE)))
                # Reserve the actual rounded paper fee inside each asset's budget.
                lo=0;hi=qty
                while lo<hi:
                    mid=(lo+hi+1)//2
                    _,cost,f=amount(buy,"buy",mid)
                    if cost+f<=budget:lo=mid
                    else:hi=mid-1
                qty=lo
                if qty<=0 or Decimal(qty)/SCALE>min(buy.ask_size,sell.bid_size):
                    break
                _,cost,f1=amount(buy,"buy",qty);_,sale,f2=amount(sell,"sell",qty)
                result+=sale-f2-cost-f1;charge+=f1+f2;before+=sale-cost;fills+=2
            else:
                trial[name]=(result,charge,before,fills)
        if len(trial)!=len(picks):
            depth_misses+=1;continue
        for name,(v,f,b,n) in trial.items():net[name]+=v;fee[name]+=f;gross[name]+=b;ins[name]+=n
        book_examples.append([row["entry"],entry["at"],row["exit"],exit_["at"]])
    n=len(book_examples)
    return dict(window_capital_chf=cash/100,book_pairs=available,excluded_for_depth=depth_misses,
                executable_pairs=n,missing_book_pairs=len(rows)-available,first_last=book_examples[:1]+book_examples[-1:] if n else [],
                results={k:dict(net_chf=net[k]/100,fees_chf=fee[k]/100,before_fees_chf=gross[k]/100,
                                simulated_fills=ins[k]) for k in picks} if n else None)


def study(data,split):
    if data["protocol"]!=PROTOCOL or not data["window_start"]<split<data["through"]:
        raise ValueError("Protocolo o corte de evaluación erróneo")
    rows,exc=observations(data)
    train=[r for r in rows if r["exit"]<split and r["known"]<split]
    test=[r for r in rows if r["entry"]>=split+STEP and r["exit"]<=data["through"]]
    if not test:raise ValueError("Falta el tramo fuera de muestra")
    fit=technical(train)
    picks=dict(bqm=fit["selected"],individual_mean=fit["without_pair_penalty"],equal_eight=list(range(8)))
    if fit["independent_selected"] is not None:picks["independent"]=fit["independent_selected"]
    return dict(protocol=PROTOCOL,input_sha256=fingerprint(data),source=data["source"],through=data["through"],
                train_test_split=split,rules=RULES,ohlc_rows=len(data["candles"]),book_boundaries=len(data["books"]),
                training_windows=len(train),test_windows=len(test),excluded=exc,train_entry_first_last=[train[0]["entry"],train[-1]["exit"]],
                test_entry_first_last=[test[0]["entry"],test[-1]["exit"]],fit=fit,
                test_results={name:metrics(test,indices) for name,indices in picks.items()},
                paired_paper=paired_execution(data,test,picks),hardware_executed=False)


def main():
    cli=argparse.ArgumentParser();sub=cli.add_subparsers(dest="action",required=True)
    c=sub.add_parser("freeze");c.add_argument("database",type=Path);c.add_argument("snapshot",type=Path);c.add_argument("--through",required=True,type=int)
    c=sub.add_parser("evaluate");c.add_argument("snapshot",type=Path);c.add_argument("--split",required=True,type=int);c.add_argument("--output",type=Path)
    args=cli.parse_args()
    if args.action=="freeze":
        data=freeze(args.database,args.through);save_once(args.snapshot,data)
        print(json.dumps(dict(source_sha256=fingerprint(data),candles=len(data["candles"]),books=len(data["books"]))))
    else:
        result=study(json.loads(args.snapshot.read_text()),args.split)
        if args.output:save_once(args.output,result)
        print(json.dumps(result,ensure_ascii=True))


if __name__=="__main__":
    main()
