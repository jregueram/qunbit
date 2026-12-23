"""Offline cut of a paper campaign. No daemon, HTTP client, clock repair or order calls."""
from collections import Counter, defaultdict
from contextlib import closing, ExitStack
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path
from statistics import mean
import argparse
import json
import math
import sqlite3

from scripts import entry_capture_study as ec
from scripts.compute_campaign import metrics
from scripts.settled_evidence import bind,require
from paper_trading.native_position_protection import confirmed
from learning.discard_followup import eligible


def describe(values):
    seq=sorted(v for v in values if v is not None)
    if not seq:
        return dict(n=0)
    return dict(n=len(seq),**{f"p{i}":round(seq[math.ceil(i*len(seq)/100)-1],6) for i in (50,95,99)})


def signature(obj):
    return (obj['request_id'],obj['ticket_id'],ec.fingerprint(obj))


def seal(key):
    return sha256(json.dumps(key,separators=(',',':')).encode()).hexdigest()


def funnel(p,epoch,cut):
    states=Counter()
    reasons=Counter()
    kinds=Counter()
    omissions=Counter()
    versions=Counter()
    direct={}
    watches={}
    proven={}
    seconds=[]
    latency=[]
    total=overlap=duplicates=unseen=excess=unlisted=blank=probes=eligible_n=0
    previous=hi=0
    discrepancy=[]
    for idx,start,end,raw,state in p.execute("""SELECT id,started,finished,body,status
        FROM native_runtime_cycles WHERE epoch_sha=? AND finished<=? ORDER BY id""",(epoch,cut)):
        total+=1
        hi=idx
        overlap+=int(start<previous)
        previous=max(previous,end)
        seconds.append(end-start)
        body=json.loads(raw)
        require(body.get('epoch_sha256',epoch)==epoch,'cycle_epoch')
        results=body.get('results',[])
        versions[body.get("sizing_policy","not_stamped")]+=1
        omissions.update(item["reason"] for item in body.get("not_evaluated",[]))
        if not results:
            blank+=1
        n=body.get('candidates')
        if type(n) is int:
            if n!=len(results):
                discrepancy.append(dict(cycle=idx,candidates=n,results=len(results)))
            unseen+=max(0,n-len(results))
            excess+=max(0,len(results)-n)
        else:
            unlisted+=1
        markets=Counter()
        for event in results:
            status=event.get('status','absent')
            states[status]+=1
            reasons[status+'/'+str(event.get('reason',''))]+=1
            if eligible(event):
                eligible_n+=1
                if event.get('discard_probe'):
                    probes+=1
                    markets[event.get('market')]+=1
            if isinstance(event.get("step_ms"),(int,float)):
                latency.append(event["step_ms"])
            if status=='native_rehearsal_fill':
                sig=signature(event['receipt'])
                require(sig not in direct,'duplicate_cycle_receipt')
                direct[sig]=(idx,ec.fingerprint(event["decision"]))
        duplicates+=sum(n-1 for n in markets.values())
        hp=body.get('hp_exit_watch') or {}
        for w in hp.get('fills',[]):
            key=(w['request_id'],w['ticket_id'],w['receipt_sha'])
            require(w['epoch_sha']==epoch and proven.get(key,(None,w['decision_sha']))[1]==w['decision_sha'],
                    'watch_integrity')
            proven.setdefault(key,(idx,w['decision_sha']))
        last=hp.get('last') or {}
        if last.get('status')=='native_rehearsal_fill':
            watches.setdefault((last['market'],last['at'],last.get('bid_at')),idx)
        kinds[state]+=1
    return dict(cycles=total,last_id=hi,results=sum(states.values()),cycle_states=kinds,cycle_policy=versions,not_evaluated=omissions,status=states,reasons=reasons,
        candidate_gap=unseen,excess=excess,mismatches=discrepancy,unknown_candidates=unlisted,empty=blank,
        overlaps=overlap,eligible=eligible_n,instrumented=probes,duplicate_probe_market=duplicates,
        direct=len(direct),watch_unique_last=len(watches),cycle_seconds=describe(seconds),
        step_ms=describe(latency)),direct,proven,watches


def order_brief(row,q,epoch,direct,proven,watches):
    receipt,b,delta=ec.verified(row,q,epoch)
    x=bind(receipt,b,row["source_seq"],row["decision_sha"])
    sig=signature(receipt)
    require(sig[:2]==(row['rid'],row['tid']),'ledger_key')
    from_cycle=direct.pop(sig,None)
    from_watch=proven.pop(sig,None)
    for z in (from_cycle,from_watch):
        if z:
            require(z[1]==row['decision_sha'],'decision_mismatch')
    candidates=[idx for (m,t,bid),idx in watches.items() if m==x['market'] and 0<=receipt['at']-t<=2
                and receipt['book']['bid_at']==bid]
    s=receipt['fill']
    qty=D(s['quantity'])
    levels=receipt.get('depth_levels') or []
    gross_vwap=sum(D(l['quantity'])*D(l['price']) for l in levels)
    if levels:
        require(sum(D(l['quantity']) for l in levels)==qty,'depth_disagreement')
    side=s['side']
    top=receipt['book']['ask' if side=='buy' else 'bid']
    fx=receipt.get("usd_conversion") or {}
    sign=1 if side=='buy' else -1
    x.update(key_sha=seal(sig),receipt_sha=sig[2],source_seq=row['source_seq'],
        linked_cycle=from_cycle[0] if from_cycle else None,linked_watch=from_watch[0] if from_watch else None,
        watch_candidates=candidates,usd=str(delta),currency=s['currency'],gross=s['gross'],fee=s['fee'],
        fx_fee_usd=fx.get('fee_usd'),fx_level=fx.get("level"),depth_levels=len(levels),
        level_impact_quote=str(sign*(gross_vwap-qty*D(top))) if levels else None,
        slippage_plus_rounding_quote=str(sign*(D(s['gross'])-gross_vwap)) if levels else None,
        authorization=row['authorization_observed_at'],decision_time=b['at'],
        fill_latency_s=round(x['at']-row['authorization_observed_at'],6),
        book_age_s=round(x['at']-receipt["book"]["bid_at" if side=='sell' else "ask_at"],6))
    return x,receipt,b


def purchase(x,receipt,b,bars,cut,roles):
    e=b['evidence']
    f=e['native_forecast']
    trace=f['allocation_trace']
    k=f['entry_reference']
    t=k['closed_at']
    require(t<=k['known_at']<=e['signal_at']<=x['at'],'signal_lookahead')
    next_bar=bars.execute("SELECT close_price,known FROM bars WHERE market=? AND close_at=? AND known BETWEEN ? AND ?",
                          (x['market'],t+300,t+300,cut)).fetchone()
    sel=f['selected']
    margin=D(str(k["remaining_return"]))-D(str(sel["roundtrip_cost_pct"]))*D(".0125")-D(trace.get("fx_reserve_fraction","0"))
    if "after_reserve_fraction" in trace:
        require(abs(margin-D(trace["after_reserve_fraction"]))<D("1e-12"),"reserve")
    versions=[]
    for v in f.get('source_roles',[]):
        # A specialist inference in a different cycle cannot be attributed to this order.
        rr=roles.execute("""SELECT requested_model,actual_model,state,finished,check_version
            FROM role_receipts WHERE cycle=? AND role=? AND finished<=? ORDER BY finished DESC LIMIT 1""",
            (str(f["signal_cycle"]),v["id"],e["signal_at"])).fetchone()
        versions.append(dict(role=v["id"],applied=v["applied"],weight_bps=v["weight_bps"],effect=v["effect"],
            veto=v["veto"],data_at=v["data_at"],same_cycle_before_signal=list(rr) if rr else None))
    review=e.get('quantum_review') or {}
    x.update(signal_at=e['signal_at'],reference=k,mean_pct=float(f["mean"])*100,
        next_pct=100*(next_bar[0]/float(k['close'])-1) if next_bar else None,
        next_known=next_bar[1] if next_bar else None,next_bar_at=t+300,
        selection=f['learning_selection'],model_input_digest=f['model_input_digest'],learned_version=f.get('learned_version'),
        training_last_label=None,interval=None,roles=versions,committee=trace["committee_factor"],
        risk=trace.get("risk143"),anchor_factor=(trace.get('hybrid_budget138') or {}).get('factor'),
        policy=(trace.get('risk143') or {}).get('sizing_order') or 'legacy_without_marker',
        stressed_roundtrip_pct=1.25*float(sel['roundtrip_cost_pct']),fx_reserve=trace.get('fx_reserve_fraction'),
        margin_pct=float(margin)*100,qpu_binding=review.get("binding"),qpu_status=review.get("status"),
        unchanged_without_qpu=review.get("binding") is False and not b.get('physical'))


def closing_trade(p,initial,sale,b):
    x,receipt,_=initial
    info=b['evidence'].get("position_protection") or {}
    marks=list(p.execute("""SELECT checked,units,basis_usd,profit_usd,peak_usd FROM native_exit_marks
        WHERE receipt=? AND checked BETWEEN ? AND ? ORDER BY checked""",
        (receipt["request_id"],x["at"],sale["at"])))
    start=x['at']
    trigger=info.get("trigger","signal")
    alarm=next((z[0] for z in marks if D(z[3])<=-D(".03")*D(z[2])),None)
    if trigger=="confirmed_net_loss":
        pair=[next((tuple(m[:4]) for m in marks if m[0]==info[k]),None) for k in ("previous_at","checked")]
        require(info['receipt']==receipt['request_id'] and all(pair) and confirmed(*pair)
                and pair[1][0]<=sale["authorization"] and D(pair[1][3])==D(info['net_pnl_usd']),'stop_pair')
    basis=-D(x['usd'])
    net=D(sale['usd'])-basis
    return dict(market=x["market"],cost_usd=str(basis),net_usd=str(net),loss_pct=float(-net/basis)*100,
        trigger=trigger,seconds=round(sale['at']-start,4),marks=len(marks),initial_mark=marks[0][3] if marks else None,
        highest_mark=str(max(D(m[3]) for m in marks)) if marks else None,
        first_loss_s=alarm-start if alarm else None,confirmation_s=info['checked']-start if trigger=='confirmed_net_loss' else None,
        confirmed_net=info.get('net_pnl_usd'),auth_s=sale['authorization']-start,order=sale,entry=x)

def compute_aux(d,q,start,cut):
    # A heartbeat today tells nothing about contact at a past cutoff.
    from backend.compute_orchestrator import proof
    q.row_factory=sqlite3.Row
    hashes={}
    jobs=Counter()
    workers=defaultdict(set)
    waits=defaultdict(list)
    for rec in q.execute("""SELECT id,kind,worker,created,finished,expires,payload,result
        FROM jobs WHERE finished BETWEEN ? AND ? AND state='completed'""",(start,cut)):
        typ,worker,created,finished=rec["kind"],rec["worker"],rec["created"],rec["finished"]
        hashes[rec["id"]]=proof(rec)
        jobs[typ]+=1
        workers[typ].add(worker)
        waits[typ].append(finished-created)
    receipts=list(d.execute("""SELECT r.kind,r.created,r.assigned,r.finished,r.started,r.ended,
            u.at,r.sha,u.receipt_sha,r.node,u.node,r.job FROM receipts r LEFT JOIN used u ON u.job=r.job
            WHERE r.finished BETWEEN ? AND ?""",(start,cut)))
    backed=[x for x in receipts if hashes.get(x[11])==x[7]]
    valid=[x for x in backed if x[6] is not None and x[3]<=x[6]<=cut and x[7]==x[8] and x[9]==x[10]]
    return dict(queue_finished=jobs,workers_by_kind={k:len(v) for k,v in workers.items()},
        queue_elapsed_s={k:describe(v) for k,v in waits.items()},
        linked_queue=len(backed),dedicated_accepted=len(receipts),dedicated_nodes=len({x[9] for x in receipts}),
        dedicated_by_kind=Counter(x[0] for x in receipts),linked_use=Counter(x[0] for x in valid),
        accepted_not_linked=len(receipts)-len(valid),dedicated_elapsed_s=describe(x[3]-x[1] for x in receipts),
        age_at_assignment_s=describe(x[2]-x[1] for x in receipts if x[2]),
        measured_s=describe(x[5]-x[4] for x in receipts if x[4] and x[5] and x[5]>=x[4]))


def read_cut(root,stack,name,cut):
    file=root/(name+".sqlite3")
    manifest=json.loads((root/("snapshot-compute.json" if name in ("compute-queue","dedicated-compute") else "snapshot.json")).read_text())[name]
    import hashlib
    with file.open("rb") as f:
        require(manifest["verified"] and manifest["start"]>=cut and
                hashlib.file_digest(f,"sha256").hexdigest()==manifest["sha256"],"bad_backup_"+name)
    con=stack.enter_context(closing(sqlite3.connect(file.resolve().as_uri()+'?mode=ro',uri=True)))
    con.execute("pragma query_only=on")
    return con


def run(root,cut,expected_epoch):
    with ExitStack() as stack:
        p,q,bars,roles,d,queue=[read_cut(root,stack,n,cut) for n in ("paper_v2","qwen-final",
                      "universe-strategy","agent-advisory","dedicated-compute","compute-queue")]
        p.row_factory=sqlite3.Row
        epoch,raw,state=p.execute("SELECT plan_sha,plan_json,state FROM native_epoch WHERE id=1").fetchone()
        plan=json.loads(raw)
        require(state=="operational_paper" and epoch==expected_epoch==plan['plan_sha256'] and
                plan["reference"]=="USD" and not plan["positions"] and plan["at"]<cut and
                all(v["currency"]=="USD" for v in plan["balances"]),"scope")
        start=plan['at']
        require(p.execute("SELECT scope FROM native_authority_scope WHERE epoch_sha=?",(epoch,)).fetchone()[0]=="owner","wrong_scope")
        initial=sum(D(v["amount"]) for v in plan["balances"])
        flow,direct,proven,watches=funnel(p,epoch,cut)
        orders=ec.ORDERS.replace("SELECT f.digest","SELECT f.request_id AS rid,f.ticket_id AS tid,f.digest")
        pending={}
        fees=Counter()
        fx=turnover=D(0)
        trades=[]
        count=0
        cash=initial
        for row in p.execute(orders,(start,cut+3600,start,cut)):
            x,r,b=order_brief(row,q,epoch,direct,proven,watches)
            # Explicit rejection is safer than treating a partial/manual inventory as a round trip.
            require(r.get("origin","automatic")=="automatic","manual_lot")
            count+=1
            m=x["market"]
            fees[x["currency"]]+=D(x["fee"])
            fx+=D(x["fx_fee_usd"] or "0")
            cash+=D(x["usd"])
            turnover+=abs(D(x['usd']))
            if x["side"]=="buy":
                require(m not in pending,"multiple_lots_need_replay")
                purchase(x,r,b,bars,cut,roles)
                pending[m]=(x,r,b)
            else:
                lot=pending.pop(m)
                require(D(lot[0]['quantity'])==D(x['quantity']),"partial_position")
                trades.append(closing_trade(p,lot,x,b))
        n=p.execute("""SELECT count(*) FROM native_order_fills WHERE json_extract(receipt,'$.epoch_sha256')=?
                     AND json_extract(receipt,'$.at')<=?""",(epoch,cut)).fetchone()[0]
        require(count==n and not direct and not proven,'unmatched_receipts')
        intervals=sorted((t["entry"]["at"],t["order"]["at"]) for t in trades)
        cursor=start
        invested=0
        for begin,end in intervals+sorted((v[0]['at'],cut) for v in pending.values()):
            invested+=max(0,end-max(cursor,begin))
            cursor=max(cursor,end)
        stats=metrics([float(t['net_usd']) for t in trades])
        z=[t['entry'] for t in trades if t['entry']['next_pct'] is not None]
        if z:
            diffs=[x['mean_pct']-x['next_pct'] for x in z]
            stats.update(paired_bars=len(z),prediction_pct=mean(x['mean_pct'] for x in z),
                next_return_pct=mean(x['next_pct'] for x in z),bias_pp=mean(diffs),
                mae_pp=mean(map(abs,diffs)),rmse_pp=math.sqrt(mean(k*k for k in diffs)),
                correct=sum(x["next_pct"]*x["mean_pct"]>0 for x in z))
        return dict(mode='paper',epoch=epoch,start=start,cut=cut,reference=plan["reference"],cash_mode=plan["cash_mode"],
            initial_usd=str(initial),cash_usd=str(cash),open_markets=sorted(pending),receipts=count,
            fees_quote={k:str(v) for k,v in fees.items()},fx_fees_usd=str(fx),abs_settlements=str(turnover),
            exposure_seconds=invested,cash_seconds=cut-start-invested,funnel=flow,stats=stats,
            buy_policies=Counter(x["entry"]["policy"] for x in trades),trades=trades,aux=compute_aux(d,queue,start,cut))


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("snapshots",type=Path)
    parser.add_argument("cut",type=int)
    parser.add_argument("epoch")
    parser.add_argument("output",type=Path)
    args=parser.parse_args()
    result=run(args.snapshots,args.cut,args.epoch)
    with args.output.open("x",encoding="utf8") as out:
        json.dump(result,out,ensure_ascii=False,indent=2,allow_nan=False)
