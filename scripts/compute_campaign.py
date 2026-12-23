"""Read-only performance check of fully settled automatic positions. No future PnL projection."""
from contextlib import closing
from decimal import Decimal as D
import json
import math
from pathlib import Path
import statistics
import time
from backend.station import fingerprint, read
from paper_trading.native_epoch_execution import NativeEpochExecutor, replay_integrity


def metrics(prices):
    n=len(prices)
    ups=sum(x for x in prices if x>0)
    losses=-sum(x for x in prices if x<0)
    path=peak=dd=0
    for x in prices:
        path+=x
        peak=max(peak,path)
        dd=max(dd,peak-path)
    mean=path/n if n else None
    sd=statistics.stdev(prices) if n>=2 else 0
    down=math.sqrt(sum(min(0,x)**2 for x in prices)/n) if n else 0
    # Raw, unannualised, per-episode ratios. Tiny samples remain descriptive only.
    return dict(closed=n,wins=sum(x>0 for x in prices),net_usd=round(path,6),expectancy_usd=mean,
        profit_factor=ups/losses if losses else None,drawdown_closed_usd=round(dd,6),
        sharpe_per_episode=mean/sd if sd and n>=3 else None,sortino_per_episode=mean/down if down and n>=3 else None)


def evaluate(root,since=0,expected_epoch=None):
    with closing(read(root,"paper_v2.sqlite3")) as db:
        epoch,plan=NativeEpochExecutor.epoch(db)
        if expected_epoch and epoch!=expected_epoch:raise ValueError("campaign changed")
        if db.execute("SELECT state FROM native_epoch WHERE id=1").fetchone()[0]!="operational_paper":
            raise ValueError("paper only")
        integrity=replay_integrity(db,epoch,plan)
        last,finished=db.execute("SELECT id,finished FROM native_runtime_cycles WHERE epoch_sha=? AND finished IS NOT NULL ORDER BY id DESC LIMIT 1",(epoch,)).fetchone()
        cash=D(db.execute("SELECT amount FROM native_cash WHERE venue='kraken' AND currency='USD'").fetchone()[0])
        rows=db.execute("""SELECT f.receipt,f.digest,t.receipt_sha,l.grant_sha,l.account_scope,
            l.authorization_status,t.status,l.authorization_observed_at,t.observed_at,l.grant_expires
            FROM native_order_fills f LEFT JOIN native_order_lifecycle l ON l.ticket_id=f.ticket_id AND l.request_id=f.request_id
            LEFT JOIN native_order_terminal t ON t.ticket_id=f.ticket_id AND t.request_id=f.request_id
            WHERE json_extract(f.receipt,'$.epoch_sha256')=? ORDER BY f.rowid""",(epoch,)).fetchall()
        paused=bool(NativeEpochExecutor.control(db,epoch))
    trade={};closed=[];fees={};fx_fee=D(0);flow=D(0)
    for raw,sha,terminal_sha,auth_sha,scope,status,final,granted,filled,deadline in rows:
        d=json.loads(raw);a=d["fill"];buy=a["side"]=="buy";market=a["market"]
        if not (sha==terminal_sha==fingerprint(d) and auth_sha==d.get("grant_sha256") and
            final=="filled" and status=="verified_grant" and scope=="owner" and granted<=filled<deadline):
            raise ValueError("unbound grant")
        fx=d.get("usd_conversion")
        fee=D(a["fee"]);fees[a["currency"]]=fees.get(a["currency"],D(0))+fee
        if fx:
            change=D(fx["delta_usd"]);fx_fee+=D(fx["fee_usd"])
        elif a["currency"]=="USD":
            change=D(a["gross"])*(-1 if buy else 1)-fee
        else:raise ValueError("missing USD settlement")
        flow+=change
        pos=trade.setdefault(market,dict(market=market,start=d["at"],quantity=D(0),net=D(0),cost=D(0),automatic=True,receipts=[]))
        pos["quantity"]+=D(a["quantity"])*(1 if buy else -1)
        pos["receipts"].append(sha)
        pos["automatic"] &= d.get("origin","automatic")=="automatic"
        pos["net"]+=change
        if buy:pos["cost"]-=change
        if pos["quantity"]<0:raise ValueError("negative position")
        if not pos["quantity"]:
            closed.append(dict(market=market,start=pos["start"],end=d["at"],automatic=pos["automatic"],
                cost_usd=float(pos["cost"]),net_usd=float(pos["net"]),receipts=pos["receipts"]))
            del trade[market]
    new=[x["net_usd"] for x in closed if x["automatic"] and x["start"]>=since]
    return dict(at=time.time(),paper=True,halted=paused,epoch=epoch,cycle=last,finished=finished,
           verified=integrity,fees={k:str(v) for k,v in fees.items()},fx_fee_usd=str(fx_fee),
           initial_usd=str(cash-flow),cash_usd=str(cash),open_positions={k:str(v["quantity"]) for k,v in trade.items()},
           episodes=closed,all=metrics([x["net_usd"] for x in closed]),since=since,new=metrics(new))


def follow(root,since,epoch,out):
    from engines.quantum.observer_health import atomic_json
    state=None
    while True:
        s=evaluate(root,since,epoch)
        key=(len(s["episodes"]),s["open_positions"],s["halted"],time.time()-s["finished"]>180)
        if state!=key:
            print(time.ctime(),s["cycle"],key,s["cash_usd"],s["new"],flush=True)
            state=key
        atomic_json(out,s)
        if key[-1] or s["halted"]:raise RuntimeError("check service")
        if s["new"]["closed"]>=3 and s["new"]["net_usd"]>0 and not s["open_positions"] and D(s["cash_usd"])>D(s["initial_usd"]):return
        time.sleep(25)


if __name__=="__main__":
    import argparse
    p=argparse.ArgumentParser()
    p.add_argument("baseline",type=Path)
    p.add_argument("out",type=Path)
    p.add_argument("--root",type=Path,default=Path("data/qunbit-v02"))
    args=p.parse_args()
    base=json.loads(args.baseline.read_text(encoding="utf-8"))
    follow(args.root,base["at"],base["ledger"]["ledger"]["epoch_sha256"],args.out)

