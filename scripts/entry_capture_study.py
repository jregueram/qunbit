"""Read-only paired-15 entry diagnostics. No orders, network or account writes.

Only first probes in the current paper campaign whose entire exit grace has
elapsed. Source evidence precedes outcomes. Never use the next cycle as a fill
proxy. Spot-only probes and USD wallet returns have different costs and sizes.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal as D, ROUND_DOWN
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time

from learning import paired15 as pair
from learning.hybrid_tournament_v93 import enc, fee, top_ok
from learning.shadow_books import SOURCE as WS
from paper_trading.native_cutover_preflight import fingerprint
from paper_trading.native_currency import NativeQuote
from paper_trading.usd139 import convert
from paper_trading.v2_market import Book

DECLINED = {"native_no_feasible_order", "native_forecast_cost_veto", "native_trade_activity_veto"}
SOURCES = {"scanner_l2", "scheduled_l2", WS}
CURRENCIES = ("USD","USDT")
SQL = """SELECT p.market,p.bar,p.cycle,p.currency,p.entered,p.due,p.entry,p.commitment,
    p.measured,p.outcome,p.digest,p.pnl,p.reason AS unpriced,p.attempted,
    t.cycle AS recorded_cycle,t.currency AS recorded_currency,t.entered AS recorded_at,
    t.quantity,t.spent,t.exited,t.proceeds,t.target,t.status,t.reason,
    o.body AS observation,o.status AS observed_status,o.at AS observed_at
 FROM paired15 p INDEXED BY paired15_cohort
 LEFT JOIN timed_probes t ON t.market=p.market AND t.bar=p.bar AND t.horizon=15
 LEFT JOIN operational_observations o ON o.cycle=p.cycle AND o.market=p.market
 WHERE p.entered BETWEEN ? AND ? AND p.reread=0 AND p.currency IN ('USD','USDT')
 ORDER BY p.entered,p.market,p.bar"""


def check(ok, label):
    if not ok:
        raise ValueError(label)


def read(root, file):
    db = sqlite3.connect((Path(root)/file).resolve().as_uri()+"?mode=ro", uri=True,timeout=.5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return db


def iso(t):
    return datetime.fromtimestamp(t,timezone.utc).isoformat(timespec="seconds")


def high32(prices):
    """A strict fresh high, excluding a repeat of an old high or a flat series."""
    if len(prices) < 32:
        return None
    tail = [D(str(x)) for x in prices[-32:]]
    check(all(p.is_finite() and p>0 for p in tail), "bad_prices")
    return tail[-1] > max(tail[:-1])


def validate_entry(r, first_cycle):
    e = pair.unpack(r["entry"],r["commitment"])
    t = e["at"]
    check(e["version"]==pair.VERSION and e["currency"] in CURRENCIES
          and e["market"].partition(":")[0] in ("gate","kraken","mexc")
          and (e["market"],e["bar"],str(e["signal_cycle"]),e["currency"],t) ==
              (r["market"],r["bar"],r["cycle"],r["currency"],r["entered"])
          and int(r["cycle"])>=first_cycle and t<=e["frozen_at"]<=t+10
          and r["due"]==t+900,"entry_identity")
    check((r["cycle"],r["currency"],t,r["due"],e["quantity"],e["spent"])==
          (r["recorded_cycle"],r["recorded_currency"],r["recorded_at"],r["target"],r["quantity"],r["spent"]),
          "probe_identity")
    if r["observation"] is None:
        check(r["status"] is None and r["reason"] is None,"missing_status_proof")
    else:
        obs = json.loads(r["observation"])
        check(obs["kind"]=="operational_result" and t<=r["observed_at"]<=t+30
              and obs["at"]==r["observed_at"] and r["status"]==r["observed_status"]
              and all(obs.get(k)==r[k] for k in ("cycle","market","currency","bar","status","reason")),
              "status_mismatch")
    q = e["quote"]
    check(top_ok(q,t) and max(float(q[k]) for k in ("ask_at","bid_at")) <= float(q["received_at"]),
          "entry_book")
    minimum, rate, slip, step = (D(str(e[k])) for k in ("minimum_fee","fee_fraction","slippage","step"))
    check(step>0 and minimum==D(".05") and rate in (D(".001"),D(".002"),D(".008"))
          and slip==D(".0005"),"unknown_economics")
    ask = D(q["ask"])*(1+slip)
    qty = ((D(10)-minimum)/(1+rate)/ask/step).to_integral_value(rounding=ROUND_DOWN)*step
    gross = qty*ask
    spent = gross+fee(gross,rate,minimum)
    check(D(e["quantity"])==qty and D(e["spent"])==spent and spent<=10
          and D(q["ask_size"])>=qty>=D(e["min_quantity"]) and gross>=D(e["min_notional"]),"entry_cost")
    check(all(m["received"]<=t<m["expires"] and 0<=m["limit"]<=100 for m in e["physical"]),
          "physical_out_of_time")
    votes = pair.decisions(e,qty,spent,e["physical"])
    check(all(enc(e[k])==enc(v) for k,v in votes.items()),"recomputed_votes")
    peak = high32([x[1] for x in e["closed_bars"]]) if votes.get("reason")!="missing_bars" else None
    return e,peak


def validate_outcome(r, entry, cutoff):
    out = pair.unpack(r["outcome"],r["digest"])
    measured = r["measured"]
    check(out.pop("parent")==r["commitment"] and out["source"] in SOURCES
          and measured==out["at"]==r["exited"] and measured<=cutoff
          and enc(out["pnl"])==r["pnl"] and out["proceeds"]==r["proceeds"],"exit_identity")
    check(all(D(out["rules"][key])>0 for key in ("min_notional","min_quantity","step")),
          "exit_rules")
    check(enc(pair.payoff(entry,out["quote"],out["rules"],out["at"],out["source"]))==enc(out),
          "exit_replay")
    return out, D(out["proceeds"])-D(entry["spent"])


def aggregate(rows):
    complete = [r for r in rows if r["net"] is not None]
    net = sum((r["net"] for r in complete),D(0))
    peaks = [r["peak"] for r in rows if r["peak"] is not None]
    models = {}
    for i,name in enumerate(pair.NAMES):
        eligible = [r for r in complete if r["votes"][i] is not None]
        pnl = [r["pnl"][i] for r in eligible]
        models[name] = dict(n=len(pnl),long=sum(r["votes"][i] for r in eligible),
                            positive=sum(v>0 for v in pnl),net=sum(pnl)/1e6 if eligible else None)
    return dict(matured=len(rows),priced=len(complete),positive=sum(r["net"]>0 for r in complete),
                net_if_long=round(float(net),6) if complete else None,
                mean_if_long=round(float(net/len(complete)),6) if complete else None,
                high32=dict(eligible=len(peaks),count=sum(peaks)),
                sources=dict(Counter(r["source"] for r in complete)),
                missing=dict(Counter(r["missing"] for r in rows if r["net"] is None)),models=models)


def capture(db,start,cutoff,first_cycle):
    lanes = defaultdict(list)
    by_cycle = {}
    proof = sha256()
    rows = db.execute(SQL,(start,cutoff-900-pair.MAX_LAG)).fetchall()
    for r in rows:
        entry,peak = validate_entry(r,first_cycle)
        check(r["due"]+pair.MAX_LAG<=cutoff, "incomplete_window")
        out,net = None,None
        if r["measured"] is not None:
            out,net = validate_outcome(r,entry,cutoff)
        else:
            check(all(r[k] is None for k in ("outcome","digest","pnl","exited","proceeds")),"partial_outcome")
        missing = r["unpriced"] if r["attempted"] is not None and r["attempted"]<=cutoff else None
        reason = r["reason"] if r["status"] in ("native_hold","native_no_feasible_order") else None
        case = dict(status=r["status"],reason=reason or r["status"] or "unclassified",peak=peak,net=net,
                    pnl=out["pnl"] if out else None,source=out["source"] if out else None,
                    votes=entry["votes"],missing=missing or "unpriced")
        lanes[r["currency"]].append(case)
        key = (r["cycle"],r["market"])
        check(key not in by_cycle,"duplicate_identity")
        by_cycle[key]=case
        proof.update(enc([r["commitment"],r["digest"],r["status"],reason]).encode())
    grouped = {}
    for ccy in CURRENCIES:
        samples = lanes[ccy]
        denied = [r for r in samples if r["status"] in DECLINED]
        grouped[ccy] = dict(all=aggregate(samples),declined=aggregate(denied),
                 high32_all=aggregate([r for r in samples if r["peak"] is True]),
                 nonhigh32_all=aggregate([r for r in samples if r["peak"] is False]),
                 by_reason={key:aggregate([r for r in samples if r["reason"]==key])
                            for key in sorted({r["reason"] for r in samples})},
                 high32_declined=aggregate([r for r in denied if r["peak"] is True]),
                 nonhigh32_declined=aggregate([r for r in denied if r["peak"] is False]))
    return grouped,by_cycle,proof.hexdigest()

ORDERS = """SELECT f.digest,f.receipt,l.intent_sha,l.decision_sha,l.authorization_status,l.account_scope,
    l.source_seq,l.grant_sha,l.grant_expires,l.authorization_observed_at,t.observed_at,t.receipt_sha,t.status
 FROM native_order_lifecycle l INDEXED BY native_lifecycle_grant_deadline
 JOIN native_order_terminal t USING(ticket_id,request_id)
 JOIN native_order_fills f USING(ticket_id,request_id)
 WHERE l.grant_expires BETWEEN ? AND ? AND t.observed_at BETWEEN ? AND ?
 ORDER BY t.observed_at,f.rowid"""


def settlement(receipt,intent):
    from decimal import ROUND_CEILING,ROUND_FLOOR
    from paper_trading.native_currency import round_step
    check(all(receipt[k]==intent[k] for k in ("fill","book","depth_levels","epoch_sha256")),"fill_changed")
    f = receipt["fill"]
    check(f["side"] in ("buy","sell") and f["currency"] in CURRENCIES,"unsupported_fill")
    qty, buy = D(f["quantity"]), f["side"]=="buy"
    rules,p = intent["rules"],intent["policy"]
    step = D(p["increment"])
    check(qty>=D(rules["min_quantity"])>0 and not qty%D(rules["lot_step"]) and step==D(".01")
          and D(p["fraction"]) in (D(".001"),D(".002"),D(".008"))
          and D(p["slippage"])==D(".0005") and D(p["minimum"])==D(".05"),"order_rules")
    volume,raw = D(0),D(0)
    for level in receipt["depth_levels"]:
        take = D(level["quantity"])
        check(0<take<=D(level["available"])-D(level["previous_spent"]) and
              0<=receipt["at"]-level["observed"]<=60 and D(level["price"])>0,"depth")
        volume += take
        raw += D(level["price"])*take
    adjusted = raw*(D("1.0005") if buy else D(".9995"))
    gross = round_step(adjusted,step,ROUND_CEILING if buy else ROUND_FLOOR)
    fee_paid = round_step(max(gross*D(p["fraction"]),D(p["minimum"])),step,ROUND_CEILING)
    check(volume==qty and adjusted>=D(rules["min_notional"]) and adjusted/qty==D(f["price"])
          and gross==D(f["gross"]) and fee_paid==D(f["fee"]),"order_cost")
    delta = -gross-fee_paid if buy else gross-fee_paid
    if f["currency"]=="USDT":
        fx = receipt["usd_conversion"]
        q = fx["book"]
        book = Book(*(D(q[k]) for k in ("bid","ask","bid_size","ask_size")),
                    *(q[k] for k in ("bid_at","ask_at","received_at")))
        leg = NativeQuote("kraken","kraken:USDTZUSD","USDT","USD",book)
        check(convert("USDT",delta,leg,receipt["at"])==fx,"fx_cost")
        delta = D(fx["delta_usd"])
    if buy:
        check(-delta==D(receipt["cost_usd"]),"dollar_cost")
    return delta


def verified(r,qwen,epoch):
    receipt = json.loads(r["receipt"])
    f = receipt["fill"]
    check(r["status"]=="filled" and r["receipt_sha"]==r["digest"]==fingerprint(receipt)
          and r["account_scope"]=="owner" and r["authorization_status"]=="verified_grant"
          and r["authorization_observed_at"]<=r["observed_at"]==receipt["at"]<r["grant_expires"]
          and receipt["epoch_sha256"]==epoch and receipt["grant_sha256"]==r["grant_sha"]
          and receipt["intent_sha256"]==r["intent_sha"],"authorization")
    record = qwen.execute("""SELECT d.body FROM decisions d JOIN decision_history h ON h.id=d.id
        WHERE d.id=? AND h.rowid=? AND json_extract(h.body,'$.action')='pending'
        AND EXISTS(SELECT 1 FROM decision_history f WHERE f.id=d.id AND f.rowid>h.rowid AND f.body=d.body)""",
        (receipt["request_id"],r["source_seq"])).fetchone()
    check(record is not None,"no_decision_history")
    decision = json.loads(record[0])
    consensus = decision["pretrade_consensus"]
    auth = decision["native_authorization"]
    check(fingerprint(decision)==r["decision_sha"] and decision["action"]=="pass"
          and decision["market"]==f["market"] and decision["side"]==f["side"]
          and D(str(decision["quantity"]))==D(f["quantity"])
          and decision["at"]<=receipt["at"] and consensus["seq"]==r["source_seq"]
          and consensus["status"]=="timely" and consensus["request_id"]==receipt["request_id"]
          and consensus["hp_opinion"]=="PASS" and consensus["started"]<=consensus["finished"]<=receipt["at"]<consensus["expires"]
          and auth["intent_sha256"]==fingerprint(auth["intent"])==r["intent_sha"],"unverified_decision")
    return receipt,decision,settlement(receipt,auth["intent"])


def purchase(receipt,decision,delta,index):
    e = decision["evidence"]["native_forecast"]
    trace = e["allocation_trace"]
    adj = trace.get("hybrid_budget138") or {}
    cap = trace.get("risk143") or {}
    signal = e["signal_cycle"]
    market = receipt["fill"]["market"]
    case = index.get((str(signal), market))
    closes = (e.get("entry_study") or {}).get("closes",[])
    reference = e["entry_reference"]
    if closes:
        check(D(str(closes[-1]))==D(reference["close"]) and
              reference["closed_at"]<=reference["known_at"]<=receipt["at"],"late_close")
    weak = adj.get("below_floor")
    saturated = None
    if weak and adj.get("after_target") is not None and cap and "sizing_order" not in cap:
        saturated = (adj["after_target"]>trace["effective_target"] and
                     adj["before_target"]>adj["after_target"] and trace["before"]==0)
    return dict(market=market,currency=receipt["fill"]["currency"],at=iso(receipt["at"]),side="buy",rule=e["selected"]["rule"],
                cost_usd=float(-delta),peak32=high32(closes),weak=weak,
                reduction_saturated=saturated,decision_cycle=str(signal),
                model_margin_pct=round(100*float(trace["after_reserve_fraction"]),5)
                    if "after_reserve_fraction" in trace else None,
                paired15="no_same_cycle" if not case else case["missing"] if case["net"] is None else "matched",
                probe_net_native=round(float(case["net"]),6) if case and case["net"] is not None else None)


def trades(orders,index):
    groups=defaultdict(list)
    buys=[]
    total=D(0)
    pairs=0
    for receipt,d,delta in orders:
        f = receipt["fill"]
        key = f["market"]
        if f["side"]=="buy":
            item = purchase(receipt,d,delta,index)
            buys.append(item)
            groups[key].append((item,D(f["quantity"]),delta))
        elif key in groups:
            # Report exact isolated round trips only. Never assign a partial,
            # pooled or earlier purchase to an unrelated later sale.
            open_lots=groups.pop(key)
            if len(open_lots)==1 and open_lots[0][1]==D(f["quantity"]):
                item,_,cost=open_lots[0]
                net=cost+delta
                item.update(closed_at=iso(receipt["at"]),net_usd=float(net))
                total+=net
                pairs+=1
    breakdown={}
    for key in ("anchor_disagreed","anchor_clear","unavailable"):
        selected = [b for b in buys if ("unavailable" if b["weak"] is None else
                    "anchor_disagreed" if "anchor" in b["weak"] else "anchor_clear")==key]
        matched = [b for b in selected if b.get("net_usd") is not None]
        breakdown[key] = dict(bought=len(selected),closed=len(matched),
                              net_usd=round(sum(b["net_usd"] for b in matched),2) if matched else None)
    return dict(bought=len(buys),closed=pairs,net_usd=float(total) if pairs else None,
                strict_high32=sum(b["peak32"] is True for b in buys),
                high32_available=sum(b["peak32"] is not None for b in buys),
                saturated=sum(b["reduction_saturated"] is True for b in buys),
                by_anchor=breakdown,buys=buys)


def report(root,cutoff,hours=12):
    check(0<hours<=24 and 0<cutoff<=time.time(),"invalid_range")
    with closing(read(root,"paper_v2.sqlite3")) as paper,closing(read(root,"qwen-final.sqlite3")) as qwen:
        epoch,raw,state=paper.execute("SELECT plan_sha,plan_json,state FROM native_epoch WHERE id=1").fetchone()
        plan=json.loads(raw)
        check(state=="operational_paper" and plan["plan_sha256"]==epoch and plan["at"]<=cutoff,"wrong_campaign")
        start=max(cutoff-3600*hours,plan["at"])
        first_cycle=plan["previous_cycle_high_water"]+1
        orders=[]
        # Local automatic grants expire within seconds. The indexed one-hour
        # tail catches every current short grant, without scanning runtime bodies.
        for r in paper.execute(ORDERS,(start,cutoff+3600,start,cutoff)):
            if r["account_scope"]=="owner" and json.loads(r["receipt"]).get("origin","automatic")=="automatic":
                orders.append(verified(r,qwen,epoch))
    with closing(read(root,pair.FILE)) as paired:
        groups,index,digest=capture(paired,start,cutoff,first_cycle)
    return dict(kind="entry_capture_15m_v1",mode="paper",authority=False,start=iso(start),
                cutoff=iso(cutoff),campaign_start=iso(plan["at"]),first_cycle=first_cycle,
                cohort_sha256=digest,code_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
                methodology=dict(horizon_s=900,grace_s=pair.MAX_LAG,declined=sorted(DECLINED),
                  high32="Last close strictly greater than the preceding 31 closes; ties excluded.",
                  probes="First probes only, <=10 native units, spot fees + slippage. Overlapping cases, no FX or compute cost.",
                  coverage="Only fully elapsed windows. Missing quotes excluded. Missing decisions remain unclassified.",
                  orders="Owner paper receipts in USD incl. FX. Isolated round trips only, variable sizes and exits.",
                  matching="Same market and exact signal cycle. Descriptive only. No causal or performance claim."),
                purchases=trades(orders,index),currencies=groups)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory",type=Path,default=Path("data/qunbit-v02"))
    parser.add_argument("--cutoff",required=True,help="ISO timestamp with UTC offset")
    parser.add_argument("--hours",default=12,type=int)
    parser.add_argument("--output",type=Path)
    args=parser.parse_args()
    clock=datetime.fromisoformat(args.cutoff)
    check(clock.tzinfo is not None,"offset_required")
    data=report(args.directory,clock.timestamp(),args.hours)
    if args.output:
        check(not args.output.resolve().is_relative_to(args.directory.resolve()),"outside_service_only")
        with args.output.open("x",encoding="utf8") as stream:
            json.dump(data,stream,ensure_ascii=False,indent=2,allow_nan=False)
    else:
        print(enc(data))


if __name__=="__main__":
    main()

