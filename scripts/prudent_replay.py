"""Isolated matched-receipt follower. No broker, authorization, signing, scheduling or network calls."""
import argparse
from contextlib import closing
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3

from learning import prudent_arbiter as policy
from paper_trading.native_cutover_preflight import fingerprint
from scripts.forward_coverage import read

JOURNAL = "prudent-shadow-v1.sqlite3"


def check(value):
    if not value:
        raise ValueError("Unverified receipt, decision, clock or inventory")


def evidence(w, q, epoch, cutoff):
    for receipt in w.execute("SELECT * FROM native_order_fills ORDER BY rowid"):
        x=json.loads(receipt["receipt"])
        if x["at"]>cutoff or x["epoch_sha256"]!=epoch:
            continue
        req, ticket = x["request_id"], x["ticket_id"]
        check(req==receipt["request_id"] and ticket==receipt["ticket_id"] and
              receipt["digest"]==fingerprint(x) and x["kind"]=="native_rehearsal_fill")
        life=w.execute("SELECT * FROM native_order_lifecycle WHERE ticket_id=? AND request_id=?",
                       (ticket,req)).fetchone()
        issued=w.execute("SELECT digest,payload,used FROM native_order_tickets WHERE id=?",(ticket,)).fetchone()
        check(life and issued and life["account_scope"]=="owner" and life["grant_sha"]==x["grant_sha256"]
              and issued[2]==1 and issued[0]==x["intent_sha256"]==life["intent_sha"]
              and issued[0]==fingerprint(json.loads(issued[1])) and
              life["signal_at"]<=life["authorization_observed_at"]<=x["at"]<life["grant_expires"])
        fill=x["fill"]
        if x.get("origin","automatic")!="automatic":
            raise ValueError("Mixed manual and automatic inventory")
        decisions=[json.loads(r[0]) for r in q.execute("SELECT body FROM decision_history WHERE id=? AND at<=?",
                                                        (req,x["at"]))]
        matched=[v for v in decisions if fingerprint(v)==life["decision_sha"]]
        check(len(matched)==1)
        decision=matched[0]
        intent=decision["native_authorization"]["intent"]
        check(decision["action"]=="pass" and fingerprint(intent)==issued[0] and intent["epoch_sha256"]==epoch
              and decision["side"]==fill["side"] and decision["market"]==fill["market"]
              and D(str(decision["quantity"]))==D(fill["quantity"]))
        forecast = decision["evidence"].get("native_forecast") or {}
        if fill["currency"]=="USD":
            delta=D(fill["gross"])*(1 if fill["side"]=="sell" else -1)-D(fill["fee"])
        else:
            check(fill["currency"]=="USDT" and x["usd_conversion"]["currency"]==fill["currency"])
            delta=D(x["usd_conversion"]["delta_usd"])
        check(delta.is_finite() and (delta>0)==(fill["side"]=="sell"))
        yield dict(at=x["at"],market=fill["market"],side=fill["side"],quantity=fill["quantity"],
                   base=fill["base"],currency=fill["currency"],delta_usd=str(delta),
                   receipt=receipt["digest"],decision=life["decision_sha"],start=life["signal_at"],
                   observed=life["authorization_observed_at"],forecast=forecast,
                   debit=str(D(fill["gross"])+D(fill["fee"])),
                   authorization=decision["evidence"].get("authorization_review"))


def follow(events, path, initial, start, cutoff):
    """All-or-nothing observed fills. Never impute the exit price of a smaller partial sale."""
    cash={"baseline":initial,"prudent":initial}
    holdings={k:{} for k in cash}
    invested={k:0. for k in cash}
    receipts=[]
    prior=start
    for event in events:
        at, side, market = event["at"],event["side"],event["market"]
        qty, delta=D(event["quantity"]), D(event["delta_usd"])
        check(qty>0 and side in ("buy","sell") and prior<=at<=cutoff)
        forecast=event["forecast"]
        verdict=policy.evaluate(path, side=side,symbol=market,forecast=forecast,
                                authorization=event["authorization"], start=event["start"],
                                observed=event["observed"],debit=event["debit"])
        row={k:event[k] for k in ("at","market","side","quantity","currency","delta_usd","receipt","decision")}
        trace=(forecast.get("allocation_trace") or {}).get("risk143") or {}
        row.update(model=forecast.get("model_method"),basis=forecast.get("learning_selection"),
                   sizing=trace.get("sizing_order","not_recorded"), prudent=verdict)
        for name,balance in cash.items():
            portfolio=holdings[name]
            if portfolio:
                invested[name]+=at-prior
            units=portfolio.get(market,D(0))
            if name=="prudent":
                if side=="buy" and (verdict["action"]!="mirror" or balance+delta<0):
                    row["applied"]=False
                    continue
                if side=="sell" and not units:
                    row.update(applied=False,exit="no_shadow_inventory")
                    continue
                if side=="sell" and units<qty:
                    row.update(applied=False,exit="partial_exit_not_identifiable")
                    continue
                row["applied"]=True
            cash[name]=balance+delta
            units+=qty if side=="buy" else -qty
            check(cash[name]>=0 and units>=0)
            if units:
                portfolio[market]=units
            else:
                portfolio.pop(market,None)
        row.update(baseline_cash=str(cash["baseline"]),prudent_cash=str(cash["prudent"]))
        receipts.append(row)
        prior=at
    summary={}
    for name,balance in cash.items():
        if holdings[name]:
            invested[name]+=cutoff-prior
        summary[name]=dict(cash_usd=str(balance),realized_if_flat=str(balance-initial) if not holdings[name] else None,
                           open_inventory={k:str(v) for k,v in holdings[name].items()},
                           all_cash_s=round(cutoff-start-invested[name],3))
    return dict(initial_usd=str(initial),start=start,cutoff=cutoff,receipts=receipts,comparison=summary,
                skipped_buys=sum(r["side"]=="buy" and not r["applied"] for r in receipts),
                policy=policy.POLICY, authority=False, matching="historical_common_fills_only")


def replay(directory, cutoff):
    with closing(read(directory,"paper_v2.sqlite3")) as w, closing(read(directory,"qwen-final.sqlite3")) as q:
        w.row_factory=q.row_factory=sqlite3.Row
        epochs=w.execute("SELECT plan_sha,plan_json FROM native_epoch").fetchall()
        check(len(epochs)==1)
        epoch,raw=epochs[0]
        plan=json.loads(raw)
        check(epoch==plan["plan_sha256"]==fingerprint({k:v for k,v in plan.items() if k!="plan_sha256"})
              and plan["reference"]=="USD" and not plan["positions"]
              and all(row["currency"]=="USD" for row in plan["balances"]) and plan["at"]<=cutoff)
        initial=sum(D(row["amount"]) for row in plan["balances"])
        records=follow(evidence(w,q,epoch,cutoff),Path(directory)/policy.FILE,initial,plan["at"],cutoff)
        records["epoch"]=epoch
    return records


def persist(directory, result):
    """Append one snapshot per campaign and cutoff. Never rewrite an earlier observation."""
    path=Path(directory)/JOURNAL
    if path.is_symlink():
        raise ValueError("Unsafe research journal")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS snapshots(
            epoch TEXT,policy TEXT,cutoff REAL,sha TEXT,body TEXT,PRIMARY KEY(epoch,policy,cutoff))""")
        key=result["epoch"],result["policy"],result["cutoff"]
        encoded=json.dumps(result,sort_keys=True,allow_nan=False)
        sha=fingerprint(result)
        db.execute("INSERT OR IGNORE INTO snapshots VALUES(?,?,?,?,?)",(*key,sha,encoded))
        old=db.execute("SELECT sha,body FROM snapshots WHERE epoch=? AND policy=? AND cutoff=?",key).fetchone()
        check(old==(sha,encoded))


if __name__=="__main__":
    a=argparse.ArgumentParser(description=__doc__)
    a.add_argument("--cut",required=True,type=Path)
    a.add_argument("--at",required=True,type=float)
    a.add_argument("--reports",required=True,type=Path)
    args=a.parse_args()
    if args.reports.resolve().is_relative_to(args.cut.resolve()):
        raise ValueError("Keep the research journal apart from input data")
    result=replay(args.cut,args.at)
    persist(args.reports,result)
    output=args.reports/f"comparacion-prudente-{int(args.at)}.json"
    output.write_text(json.dumps(result,indent=2,allow_nan=False),encoding="utf8")
    print(result["comparison"],result["skipped_buys"])
