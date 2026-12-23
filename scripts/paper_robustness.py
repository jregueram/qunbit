"""Offline sensitivities only. All eligible exits end at or before the original fill."""
import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
from decimal import Decimal as D
from pathlib import Path
import json
import time
import sqlite3
from hashlib import sha256

from scripts.paper_cut import read_cut, require, ec, seal
from paper_trading.native_currency import FeePolicy, NativeInputError, NativeQuote
from paper_trading.native_valuation import amounts,check_lot,COST_VERSION
from paper_trading.usd139 import convert
from paper_trading.v2_market import Book

# One instrument per family, same time boundaries. No ticker substitution.
REFERENCE={"gold_token":"gate:XAUT_USDT","silver_token":"gate:SLVON_USDT",
           "equity_token":"mexc:AAPLONUSDT","fiat":"kraken:ZGBPZUSD","crypto":"gate:BTC_USDT"}
HORIZONS=(300,3600,14400,86400,604800)
EXIT_ARMS=("take_1R","at_forecast_end","positive_retrace","take_0.5R")
PROTOCOL=dict(version=1,cost=COST_VERSION,arms=EXIT_ARMS,control="receipt_and_cash",
              risk_fraction=".03",arm_fraction=".005",delay_s=2,timeout_s=15,stress_bps=10,
              overlap=False,additional_positions=False,alpha_family=.05,alpha_each=.05/len(EXIT_ARMS),
              evaluation="one_future_90_day_block",min_days=30,promotion=False)


def terms(receipt,intent,qty):
    """Walk the levels actually recorded, never extrapolate a best price."""
    f=receipt["fill"]
    rules=intent["rules"]
    try:
        check_lot(qty,rules["lot_step"],rules["min_quantity"])
        left=qty
        raw=D(0)
        for l in receipt["depth_levels"]:
            available=D(l["available"])-D(l["previous_spent"])
            require(available>=0,"negative_capacity")
            take=min(left,available)
            raw+=take*D(l["price"])
            left-=take
            if not left:
                break
        if left:
            return None,"insufficient_recorded_levels"
        policy=FeePolicy(*(D(intent["policy"][k]) for k in ("fraction","minimum","slippage","increment")))
        _,gross,fee=amounts(f["side"],raw,policy,min_notional=rules["min_notional"])
        flow=(-gross if f["side"]=="buy" else gross)-fee
        if f["currency"]=="USD":
            return flow,None
        fx=receipt.get("usd_conversion")
        if not fx:
            return None,"missing_fx"
        b=fx["book"]
        book=Book(*(D(b[k]) for k in ("bid","ask","bid_size","ask_size")),
                  *(b[k] for k in ("bid_at","ask_at","received_at")))
        leg=NativeQuote("kraken",fx["market"],f["currency"],"USD",book)
        return D(convert(f["currency"],flow,leg,receipt["at"])["delta_usd"]),None
    except NativeInputError as err:
        return None,err.reason


def scale(pair):
    """Counterfactual size at the same instants. Never size from future sell depth."""
    (buy,bi),(sale,si)=pair
    step=D(bi["rules"]["lot_step"])
    qty=D(buy["fill"]["quantity"])
    result={}
    for usd in (50,100,200,500):
        # Keep the original nominal participation, round downward to the lot.
        size=(qty*usd/100//step)*step
        debit,why=terms(buy,bi,size)
        item=result[str(usd)]=dict(units=str(size),entry_rejection=why)
        if debit is None:
            continue
        if -debit>D(usd)/4:
            item["entry_rejection"]="asset_cap"
            continue
        credit,why=terms(sale,si,size)
        item.update(entry=str(debit),exit_rejection=why,inventory_at_risk=credit is None,
                    net_usd=str(debit+credit) if credit is not None else None)
    return result


def exits(trade,marks):
    """Mark is an alternative executable indication, never the trigger tick itself."""
    basis=D(trade["cost_usd"])
    start=trade["entry"]["at"]
    end=trade["order"]["at"]
    path=[]
    previous=start
    for t,b,profit in marks:
        require(previous<t<=end and D(b)==basis and D(profit).is_finite(),"trajectory")
        path.append((t,D(profit)))
        previous=t
    risk=basis*D(PROTOCOL["risk_fraction"])
    results={}
    for arm in EXIT_ARMS:
        peak=D(0)
        fire=None
        value=None
        for t,profit in path:
            if t>=end:
                break
            peak=max(peak,profit)
            if fire is not None:
                if t-fire>PROTOCOL["timeout_s"]:
                    break
                if t-fire>=PROTOCOL["delay_s"]:
                    value=(t,profit)
                    break
                continue
            if ((arm=="at_forecast_end" and t>=trade["entry"]["next_bar_at"])
              or (arm=="take_1R" and profit>=risk)
              or (arm=="take_0.5R" and profit>=risk/2)
              or (arm=="positive_retrace" and peak>=basis*D(PROTOCOL["arm_fraction"]) and 0<profit<=peak/2)):
                fire=t
        net=value[1] if value else D(trade["net_usd"])
        results[arm]=dict(signal=fire,price_time=value[0] if value else None,
            status="early_mark" if value else "original_exit_timeout" if fire else "original_exit",
            net=str(net),adverse=str(net-basis*PROTOCOL["stress_bps"]/10000),
            cash_extra_s=end-value[0] if value else 0)
    return results


def windows(bars,cut):
    """Same UTC grid over the last seven days. Closed bars are not tradable quotes."""
    start=cut-604800
    grid={}
    for family,market in REFERENCE.items():
        grid[family]={t:(D(str(price)),known) for t,price,known in bars.execute(
            "SELECT close_at,close_price,known FROM bars WHERE market=? AND close_at BETWEEN ? AND ? AND known<=?",
            (market,start,cut,cut)) if price>0 and known>=t}
    report={}
    for h in HORIZONS:
        end=int(cut//300)*300
        slots=list(range(end-h,end-604800-1,-h))
        results={}
        joint=set(slots)
        for family,obs in grid.items():
            available={t for t in slots if t in obs and t+h in obs}
            timely={t for t in available if obs[t][1]<=t+60 and obs[t+h][1]<=t+h+60}
            joint &= timely
            results[family]=dict(market=REFERENCE[family],slots=len(slots),two_closes=len(available),
                timely=len(timely),unchanged=sum(obs[t][0]==obs[t+h][0] for t in timely))
        for family,obs in grid.items():
            results[family]["paired_mean_close_pct"]=float(sum(
                (obs[t+h][0]/obs[t][0]-1)*100 for t in joint)/len(joint)) if joint else None
        report[h]=dict(by_family=results,common_n=len(joint),net_comparable=False,cash_usd=100)
    return report


def probe_coverage(p,d,epoch,start,cut):
    cycles={r[0] for r in p.execute("SELECT id FROM native_runtime_cycles WHERE epoch_sha=? AND finished<=?",(epoch,cut))}
    counts=Counter()
    outside=Counter()
    groups=defaultdict(Counter)
    for idx,m,t,due,state,measured,body in d.execute("""SELECT cycle,market,decided,due,state,measured,entry
        FROM probes WHERE epoch=? AND decided BETWEEN ? AND ?""",(epoch,start,cut)):
        if idx not in cycles:
            outside[idx]+=1
            continue
        entry=json.loads(body)
        if due+30>cut:
            label="window_open"
        elif measured is None or measured>cut or state=="pending":
            label="unresolved_at_cut"
        elif state=="measured" and not due<=measured<=due+30:
            label="outside_window"
        else:
            label=state
        counts[label]+=1
        if m in REFERENCE.values():
            g=groups[m]
            g[label]+=1
            if entry.get("quantity"):
                g['observed_lot']+=1
            if entry.get('error'):
                g['entry_error']+=1
            # A probe missing the original rules cannot validate a sale.
            if entry.get("version")!=COST_VERSION:
                g['legacy_only']+=1
    return dict(states=counts,excluded_unfinished_or_absent=outside,reference_markets=groups)

def experiment(epoch):
    stamp=time.time()
    rule=dict(protocol=PROTOCOL,epoch=epoch,registered=stamp,end=stamp+90*86400,
              code=sha256(Path(__file__).read_bytes()).hexdigest())
    return dict(rule=rule,sha256=seal(rule))


def validate(exp,epoch,cut):
    rule=exp['rule']
    require(exp["sha256"]==seal(rule) and seal(rule["protocol"])==seal(PROTOCOL)
          and rule["epoch"]==epoch and rule["registered"]<cut<=rule["end"]
          and rule["code"]==sha256(Path(__file__).read_bytes()).hexdigest(),"wrong_protocol")
    return rule["registered"]


def review(root,c,exp=None):
    epoch,cut=c["epoch"],c["cut"]
    if exp:
        from scripts.paper_cut import run
        require(c==json.loads(json.dumps(run(root,cut,epoch))),"campaign_content_changed")
    start=validate(exp,epoch,cut) if exp else c["start"]
    selected=[t for t in c["trades"] if t["entry"]["at"]>start]
    replay=[]
    previous=start
    with ExitStack() as stack:
        p,q,bars,d=[read_cut(root,stack,name,cut) for name in (
            "paper_v2","qwen-final","universe-strategy","discard-followup")]
        p.row_factory=sqlite3.Row
        by_sha={}
        for row in p.execute(ec.ORDERS,(c["start"],cut+3600,c["start"],cut)):
            a,b,delta=ec.verified(row,q,epoch)
            by_sha[row["digest"]]=(a,b["native_authorization"]["intent"],delta)
        for t in selected:
            entry,sale=t["entry"],t["order"]
            require(previous<entry["at"]<sale["at"]<=cut,"overlap_or_lookahead")
            previous=sale["at"]
            buy,bi,debit=by_sha[entry["receipt_sha"]]
            sold,si,credit=by_sha[sale["receipt_sha"]]
            require(buy["fill"]["market"]==sold["fill"]["market"]==t["market"] and
                    buy["at"]==entry["at"] and sold["at"]==sale["at"] and
                    debit+credit==D(t["net_usd"]) and -debit==D(t["cost_usd"]) and
                    buy["fill"]["quantity"]==sold["fill"]["quantity"],"mismatched_trade")
            marks=p.execute("""SELECT checked,basis_usd,profit_usd FROM native_exit_marks
                WHERE receipt=? AND checked BETWEEN ? AND ? ORDER BY checked""",
                (buy['request_id'],buy['at'],sold['at']))
            sizes=scale(((buy,bi),(sold,si)))
            require(sizes["100"].get("net_usd")==t["net_usd"],"replay_mismatch")
            replay.append(dict(market=t["market"],control=t["net_usd"],size=sizes,variants=exits(t,marks)))
        arms={}
        for arm in EXIT_ARMS:
            pairs=[(r["variants"][arm],D(r["control"])) for r in replay]
            arms[arm]=dict(n=len(pairs),early=sum(a["price_time"] is not None for a,_ in pairs),
                  net=str(sum((D(a["net"]) for a,_ in pairs),D(0))),
                  adverse=str(sum((D(a["adverse"]) for a,_ in pairs),D(0))),
                  sacrificed=str(sum((max(D(0),b-D(a["net"])) for a,b in pairs),D(0))),
                  seconds_saved=sum(a["cash_extra_s"] for a,_ in pairs))
        return dict(cut=cut,epoch=epoch,start=start,mode="forward" if exp else "exploratory",
            protocol=PROTOCOL,by_arm=arms,replay=replay,evidence=probe_coverage(p,d,epoch,start,cut),
            descriptive_windows=windows(bars,cut) if not exp else None,auto_promote=False)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("root",type=Path)
    parser.add_argument("campaign",type=Path)
    parser.add_argument("out",type=Path)
    group=parser.add_mutually_exclusive_group()
    group.add_argument("--freeze",action="store_true")
    group.add_argument("--follow",type=Path)
    a=parser.parse_args()
    c=json.loads(a.campaign.read_bytes())
    if a.freeze:
        require(not c["open_markets"],"open_at_baseline")
        result=experiment(c["epoch"])
    else:
        result=review(a.root,c,json.loads(a.follow.read_bytes()) if a.follow else None)
    with a.out.open("x",encoding="utf8") as f:
        json.dump(result,f,ensure_ascii=False,indent=2,allow_nan=False)


if __name__=="__main__":
    main()
