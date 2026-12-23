"""Read-only, fixed-cut diagnostic. No connection to any order or publication API."""
from collections import Counter, defaultdict
from contextlib import closing
from decimal import Decimal as D
from agents.analysts import technical
from pathlib import Path
import argparse
import gzip
import json
import sqlite3

from paper_trading.native_currency import FeePolicy
from paper_trading.native_valuation import amounts, check_lot
from paper_trading.native_signal_scan import remaining_entry_return
from paper_trading.native_epoch_execution import replay_integrity
from paper_trading.native_cutover_preflight import fingerprint

CUT = 1797890400
FX = FeePolicy(D(".002"), D(".05"), D(".0005"), D(".01"))


def require(ok, error):
    if not ok:
        raise ValueError(error)


def db(root, name):
    conn = sqlite3.connect((root / (name + ".sqlite3")).resolve().as_uri() + "?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    return conn


def version(cycle):
    # V26/deployment-1797791892, -1797794043, -1797794233.
    # Exact sizing policy boundary, then first cycles after file replacement, inferred.
    if cycle >= 1885746:
        return "2026.12.20.18*"
    if cycle >= 1885734:
        return "2026.12.20.17*"
    if cycle >= 1885592:
        return "2026.12.20.16*"
    return "pre16"


def mid(b):
    return (D(b["ask"]) + D(b["bid"])) / 2


def raw(levels, qty):
    require(qty > 0 and sum(D(x["quantity"]) for x in levels) == qty, "lot mismatch")
    require(all(D(x["quantity"]) > 0 and D(x["price"]) > 0 for x in levels), "bad level")
    return sum(D(x["quantity"]) * D(x["price"]) for x in levels)


def leg(r, ticket):
    """USD identity: mid-value minus all frictions = cash delta, for either side."""
    f, b = r["fill"], r["book"]
    require(ticket["fill"] == f and ticket["book"] == b, "ticket")
    fx = r.get("usd_conversion")
    require(bool(fx) == (f["currency"] == "USDT") and f["currency"] in ("USD", "USDT"), "reference")
    sign = 1 if f["side"] == "buy" else -1
    qty = D(f["quantity"])
    rules = ticket["rules"]
    check_lot(qty, rules["lot_step"], rules["min_quantity"])
    policy = FeePolicy(**{k: D(v) for k, v in ticket["policy"].items()})
    x = raw(r["depth_levels"], qty)
    require(all(D(z["quantity"]) + D(z["previous_spent"]) <= D(z["available"])
                and z["observed"] <= r["at"] for z in r["depth_levels"]), "depth")
    adjusted, gross, fee = amounts(f["side"], x, policy, min_notional=rules["min_notional"])
    require((gross, fee) == (D(f["gross"]), D(f["fee"])), "price")
    fx_mid = mid(fx["book"]) if fx else D(1)
    top = D(b["ask" if sign > 0 else "bid"])
    costs = dict(spread=(top-mid(b))*qty*sign*fx_mid, depth=(x-top*qty)*sign*fx_mid,
                 asset_slip=(adjusted-x)*sign*fx_mid, asset_round=(gross-adjusted)*sign*fx_mid,
                 asset_fee=fee*fx_mid)
    delta = -sign * gross - fee
    if fx:
        q = abs(delta)
        rate = D(fx["level"])
        a, g, c = amounts(f["side"], q * rate, FX)
        require(q == D(fx["quantity"]) <= D(fx["available"]) and
                (g, c) == (D(fx["gross_usd"]), D(fx["fee_usd"])), "conversion")
        costs.update(fx_spread=(rate-fx_mid)*q*sign, fx_slip=(a-q*rate)*sign,
                     fx_round=(g-a)*sign, fx_fee=c)
        delta = -sign * g - c
        require(delta == D(fx["delta_usd"]), "cash")
    ideal = -sign * qty * mid(b) * fx_mid
    require(abs(ideal - sum(costs.values()) - delta) < D("1e-15"), "cost identity")
    return delta, ideal, costs, policy


def breakeven(buy, policy, debit, rules):
    """Minimum sell VWAP relative to current bid, freezing entry FX and quantity."""
    qty = D(buy["fill"]["quantity"])
    b = buy["book"]
    fx = buy.get("usd_conversion")

    def proceeds(price):
        _, gross, fee = amounts("sell", qty*price, policy)
        net = gross-fee
        if fx:
            _, g, c = amounts("sell", net*D(fx["book"]["bid"]), FX)
            return g-c
        return net

    bid = D(b["bid"])
    lo, hi = bid, 2*bid
    require(proceeds(hi) >= debit > proceeds(lo), "break-even outside bounds")
    for _ in range(64):
        half = (lo+hi)/2
        if proceeds(half) < debit:
            lo = half
        else:
            hi = half
    require(qty*hi*(1-policy.slippage) >= D(rules["min_notional"]), "minimum")
    return dict(required_sell_vwap=hi, rise_from_bid_pct=100*(hi/bid-1),
                cover_bid=D(b["bid_size"])/qty, cover_ask=D(b["ask_size"])/qty,
                top_lot_at_entry=qty <= D(b["bid_size"]),
                fx_at_threshold=(not fx or qty*hi <= D(fx["book"]["bid_size"])))


def alternatives(marks, bought, debit, net):
    candidates = {"time60": lambda t, v: t >= bought + 60,
                  "time300": lambda t, v: t >= bought + 300,
                  "target1": lambda t, v: v >= debit/100}
    return {k: next((v for t, v in marks if rule(t,v)), net) for k,rule in candidates.items()}


def ledger(p, q, epoch, plan, groups):
    rows = p.execute("""SELECT f.rowid,f.receipt,t.payload,l.authorization_status,n.status,
            n.receipt_sha,l.grant_sha,l.authorization_observed_at,l.grant_expires
            FROM native_order_fills f JOIN native_order_tickets t ON t.id=f.ticket_id
            JOIN native_order_lifecycle l ON l.ticket_id=f.ticket_id AND l.request_id=f.request_id
            JOIN native_order_terminal n ON n.ticket_id=f.ticket_id AND n.request_id=f.request_id
            WHERE json_extract(f.receipt,'$.at') <= ? ORDER BY f.rowid""", (CUT,)).fetchall()
    require(len(rows) == p.execute("SELECT count(*) FROM native_order_fills WHERE json_extract(receipt,'$.at')<=?", (CUT,)).fetchone()[0], "incomplete chain")
    cash = sum(D(b["amount"]) for b in plan["balances"] if b["currency"] == "USD")
    initial = cash
    require(not plan["positions"] and len(plan["balances"]) == 1, "unsupported opening")
    closed = []
    pos = {}
    for i, rec, tick, auth, status, digest, grant, observed, expires in rows:
        r, ticket = json.loads(rec), json.loads(tick)
        f = r["fill"]
        require(r["epoch_sha256"] == epoch and auth == "verified_grant" and status == "filled"
                and digest == fingerprint(r) and grant == r["grant_sha256"]
                and observed <= r["at"] < expires, "authorization")
        delta, ideal, costs, policy = leg(r, ticket)
        decision = json.loads(q.execute("select body from decisions where id=?", (r["request_id"],)).fetchone()[0])
        require(decision["at"] <= r["at"] and decision["market"] == f["market"] and
                decision["side"] == f["side"] and decision["action"] == "pass", "decision")
        ev = decision["evidence"]
        pred = ev.get("native_forecast", {})
        cycle = pred.get("signal_cycle")
        if not cycle:
            cycle = p.execute("select max(id) from native_runtime_cycles where started<=?", (r["at"],)).fetchone()[0]
        v = version(int(cycle))
        for g in [groups["all"],groups[v]]:
            g["counts"]["verified_grant"] += 1
            g["counts"]["filled_"+f["side"]] += 1
            g["counts"]["applied_roles_filled"] += sum(int(bool(x.get("applied"))) for x in ev.get("source_roles", []))
            g["counts"]["role_veto_filled"] += sum(int(bool(x.get("veto"))) for x in ev.get("source_roles", []))
        cash += delta
        market = f["market"]
        if f["side"] == "buy":
            require(market not in pos, "multiple lots require separate attribution")
            ref = pred.get("entry_reference")
            mean = D(pred["mean"])
            risk = pred["allocation_trace"].get("entry_risk_shadow", {})
            x = dict(buy=i, market=market, cycle=int(cycle), version=v, start=r["at"],
                     debit=-delta, quantity=D(f["quantity"]), cost=costs, ideal=ideal,
                     mean=mean, stress=risk.get("stressed_net_margin_fraction"),
                     receipt=r["request_id"], **breakeven(r, policy, -delta, ticket["rules"]))
            if ref:
                remain = remaining_entry_return(mean, D(ref["close"]), D(ref["midpoint"]))
                require(abs(remain-D(ref["remaining_return"])) < D("1e-12"), "forecast replay")
                x.update(remaining=remain, consumed=mean-remain, seconds_from_close=r["at"]-ref["closed_at"])
            study = pred.get("entry_study") or {}
            if study.get("closes") and study["at"] <= decision["at"]:
                prices = list(study["closes"][-32:]) + [float(mid(r["book"]))]
                tech = technical({"history": {market: prices}})[1]
                x.update(technical=tech["signals"][market], change=tech["change"][market],
                         study_votes=study.get("votes"))
            pos[market] = x
        else:
            x = pos.pop(market)
            require(x["quantity"] == D(f["quantity"]), "partial close not supported")
            x.update(sale=i, exit_cycle=int(cycle), duration=r["at"]-x["start"],
                     credit=delta, pnl=delta-x["debit"], cash_after=cash,
                     trigger=ev.get("position_protection", {}).get("trigger") or pred.get("selected", {}).get("exit_trigger"),
                     exit_mean=pred.get("mean"), exit_target=pred.get("allocation_trace", {}).get("effective_target"))
            x["ideal"] += ideal
            for k,a in costs.items():
                x["cost"][k] += a
            rid = x.pop("receipt")
            marks = [(t,D(v)) for t,v in p.execute("""select checked,profit_usd from native_exit_marks
                where receipt=? and checked between ? and ? order by checked""", (rid,x["start"],r["at"]))]
            if marks:
                peak = max(v for _,v in marks)
                x.update(peak=peak, worst=min(v for _,v in marks), marks=len(marks),
                         profit_given_back=max(D(0),peak-max(x["pnl"],D(0))),
                         alternatives=alternatives(marks,x["start"],x["debit"],x["pnl"]))
            closed.append(x)
    require(not pos, "nonflat historical cutoff, rerun at original cutoff")
    require(cash-initial == sum(x["pnl"] for x in closed), "balance")
    return dict(initial=initial, cash=cash, realized=cash-initial, unrealized=0, open=0, closed=closed,
                liquidatable=cash, partial=0, fees_usd=sum(x["cost"].get("fx_fee",D(0)) for x in closed),
                fees_quote=sum(D(json.loads(r[1])["fill"]["fee"]) for r in rows))


def buckets():
    return dict(counts=Counter(), first=Counter(), simultaneous_screen=Counter(),
                outcomes=Counter(), markets=set(), blockers=Counter())


def record(group, x, status, first, rejection, pred, screen):
    c = group["counts"]
    c["results"] += 1
    group["markets"].add(x.get("market", "?"))
    group["first"][first] += 1
    group["outcomes"][status] += 1
    technical = status in ("native_market_unavailable","native_bars_stale","native_catalog_stale",
                           "native_forecast_wait","native_forecast_missing","native_signal_expired")
    if technical:
        c["technical_or_pending"] += 1
    elif status not in ("native_rehearsal_fill", "native_hold"):
        c["other_abstentions"] += 1
    if x.get("quote_forecast138") or pred.get("forecast_used") is not None or pred.get("mean") is not None:
        c["dated_model_or_quote"] += 1
    if pred.get("forecast_used") is not None or pred.get("mean") is not None:
        c["numeric_forecasts"] += 1
    if (pred.get("target_fraction") or pred.get("initial_model_target") or 0) > 0:
        c["positive_target"] += 1
    if screen:
        c["screens"] += 1
        c["model_proposals"] += int(bool(screen.get("selected")))
        if len(rejection) > 1:
            c["multiple_screen_checks"] += 1
        for k in rejection:
            group["simultaneous_screen"][(first + " / " + k)] += 1
    if "veto" in status or "veto" in first:
        c["explicit_veto"] += 1
    if status == "native_no_feasible_order":
        group["blockers"][first] += 1


def probes_and_cycles(p, epoch, groups, trace):
    pending = {}
    sql = """SELECT id,started,finished,status,body FROM native_runtime_cycles WHERE epoch_sha=?
             AND finished<=? ORDER BY id"""
    for i, started, finished, state, b in p.execute(sql, (epoch,CUT)):
        a = json.loads(b)
        v = version(i)
        for group in (groups[v], groups["all"]):
            c = group["counts"]
            c["cycles"] += 1
            c["valuation_unavailable"] += int(state=="valuation_unavailable")
            c["cycle_candidates_logged"] += a.get("candidates",0) or 0
            missing = a.get("not_evaluated") or 0
            c["not_evaluated"] += len(missing) if isinstance(missing,list) else missing
            c["history_request_ok"] += sum(y in ("ready","pending","retry_ready","retry_pending")
                        for y in a.get("forecast_prefetch",{}).values())
        for j,x in enumerate(a.get("results",[])):
            status = x["status"]
            first = x.get("reason") or status
            screen = x.get("screen") or {}
            pred = x.get("forecast") or x.get("decision",{}).get("evidence",{}).get("native_forecast",{})
            reject = {k:n for k,n in (screen.get("rejected") or {}).items() if n}
            reject.update({k:n for k,n in (screen.get("lot_blockers") or {}).items() if n})
            for group in (groups[v], groups["all"]):
                record(group,x,status,first,reject,pred,screen)
            e = x.get("discard_probe")
            if e and e.get("currency") in ("USD","USDT") and x.get("side") != "sell" and not D(str(x.get("held") or 0)):
                pending[i,x["market"]] = (first,finished,fingerprint(e),bool(pred.get("input_digest") and pred.get("input_digest")==e.get("signal")))
            trace.write(json.dumps(dict(cycle=i, ordinal=j, market=x.get("market"), version=v, at=finished,
                    status=status, reason=first, screen_counts=reject, side=x.get("side"),
                    prediction=pred.get("forecast_used",pred.get("mean")), proposal=bool(screen.get("selected")),
                    digest=fingerprint(x)), ensure_ascii=False)+"\n")
    for group in groups.values():
        group["counts"]["distinct_markets_observed"] = len(group.pop("markets"))
    return pending


def verify_probe(market,e,o,due,measured):
    """Conservative use of native quotes. Require priceable documented lot and policy."""
    if any(k not in e for k in ("market","rules","increment","slippage")):
        raise KeyError("legacy")
    require(e.get("market") == market and e["currency"] in ("USD","USDT")
            and e["currency"] == o["currency"] and e["at"] + 300 == due, "identity")
    require(due <= o["received"] <= measured <= due + 30 and measured <= CUT, "late")
    qty = D(e["quantity"])
    for levels, increasing in [(e["levels"],True), (o["levels"],False)]:
        prices = [D(l["price"]) for l in levels]
        require(prices == sorted(set(prices),reverse=not increasing), "unordered")
    for l, quote in zip(o["levels"], o["bids"], strict=False):
        require(D(l["price"]) == D(quote[0]) and D(l["quantity"]) <= D(quote[1]) and
                l["at"] == quote[2], "unexecutable")
    require(len(o["levels"]) <= len(o["bids"]), "short book")
    require(D(o["quantity"]) == qty, "inventory")
    rules = e["rules"]
    check_lot(qty, rules["lot_step"], rules["min_quantity"])
    require(all(e["seen"]-60 <= l["at"] <= e["seen"] <= e["at"] for l in e["levels"]), "stale")
    require(all(due <= l["at"] <= o["received"] for l in o["levels"]), "stale")
    policy = FeePolicy(*[D(e[k]) for k in ("rate","minimum_fee","slippage","increment")])
    _,g,c = amounts("buy",raw(e["levels"],qty),policy,min_notional=rules["min_notional"])
    require(g+c == D(e["cost"]) and g == D(e["gross"]) and c == D(e["fee"]), "entry")
    _,g,c = amounts("sell",raw(o["levels"],qty),policy,min_notional=rules["min_notional"])
    net = g-c-D(e["cost"])
    require(g == D(o["gross"]) and c == D(o["fee"]) and net == D(o["net_profit_quote"]), "exit")
    return net


def outcome(stats,net):
    stats["measured"] += 1
    stats["positive"] += int(net>0)
    stats["negative"] += int(net<0)
    stats["flat"] += int(net==0)
    stats["sum_losses_avoided"] += max(-net,D(0))
    stats["sum_wins_missed"] += max(net,D(0))


def rejected(d, epoch, pending, trace):
    pools = defaultdict(Counter)
    counts = Counter()
    last = {}
    later_by_version = defaultdict(Counter)
    sql = """SELECT cycle,market,decided,due,entry,state,measured,outcome FROM probes
             WHERE epoch=? AND decided<=? ORDER BY cycle,decided"""
    # Chronological ordering per market. Last source is eligible for only its first later observation.
    for i,m,t,due,a,state,measured,b in d.execute(sql,(epoch,CUT)):
        if (i,m) not in pending:
            counts["no_matching_candidate"] += 1
            continue
        first,finished,digest,signal_ok = pending[i,m]
        e = json.loads(a)
        if digest != fingerprint(e) or e["at"]!=t or not t<=finished<due:
            counts["unbound"] += 1
            continue
        cur = e["currency"]
        key = (m,cur)
        same = pools["same/"+cur+"/"+first]
        same["candidates"] += 1
        later = None
        prev = last.pop(key,None)
        if prev and prev[3] and prev[1] < e["seen"] <= prev[1]+60 and all(
                v["at"] > prev[1] for v in e.get("levels",[])):
            later = pools["next/"+cur+"/"+prev[2]]
            later["candidates"] += 1
        last[key] = (i,finished,first,signal_ok)
        if not signal_ok:
            counts["missing_signal_hash"] += 1
            continue
        if due+30 > CUT or state!="measured":
            counts["right_censored" if due+30>CUT else state] += 1
            continue
        try:
            net = verify_probe(m,e,json.loads(b),due,measured)
        except KeyError:
            counts["legacy_missing_fields"] += 1
            continue
        except (ValueError,ArithmeticError) as exc:
            counts["excluded_"+str(exc)[:45]] += 1
            continue
        outcome(same,net)
        counts["contemporary"] += 1
        if later is not None:
            outcome(later,net)
            outcome(later_by_version[version(prev[0])+"/"+cur+"/"+prev[2]],net)
            counts["later"] += 1
            trace.write(json.dumps(dict(rejected=prev[0],reason=prev[2],decision_cutoff=prev[1],
                                subsequent=i,entry=e["seen"],exit=measured,market=m,
                                currency=cur,net=str(net)),ensure_ascii=False)+"\n")
    return dict(coverage=counts, by_filter=pools, subsequent_by_version=later_by_version)


def summarize(result):
    a = result["account"]
    trades = a["closed"]
    keys = sorted(set().union(*(x["cost"] for x in trades)))
    components = {k:sum(x["cost"].get(k,0) for x in trades) for k in keys}
    vwap_floor = min(x["rise_from_bid_pct"] for x in trades)
    close_alt = {k:sum(x["alternatives"][k] for x in trades) for k in ("time60","time300","target1")}
    close_alt["actual"] = a["realized"]
    close_alt["cash"] = 0
    close_alt["cover_bid"] = sum(x["pnl"] for x in trades if x["top_lot_at_entry"])
    a.update(friction=components,ideal=sum(x["ideal"] for x in trades), alternatives=close_alt,
             minimum_break_even_pct=vwap_floor)
    return result


def diagnostic(root,out):
    out.mkdir(parents=True,exist_ok=True)
    groups = defaultdict(buckets)
    with closing(db(root,"paper_v2")) as p, closing(db(root,"qwen-final")) as q:
        p.execute("begin")
        epoch,plan,state = p.execute("select plan_sha,plan_json,state from native_epoch where id=1").fetchone()
        plan = json.loads(plan)
        require(state=="operational_paper" and plan["at"]<CUT, "campaign")
        replay_integrity(p,epoch,plan)
        account = ledger(p,q,epoch,plan,groups)
        with gzip.open(out/"diagnostic_trace.jsonl.gz","wt",encoding="utf-8") as trace:
            pending = probes_and_cycles(p,epoch,groups,trace)
    with closing(db(root,"discard-followup")) as d, gzip.open(
            out/"diagnostic_after.jsonl.gz","wt",encoding="utf-8") as trace:
        reject = rejected(d,epoch,pending,trace)
    return summarize(dict(cutoff=CUT, start=plan["at"], account=account, funnel=groups,rejections=reject))


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("data",type=Path)
    cli.add_argument("out",type=Path)
    args=cli.parse_args()
    report=diagnostic(args.data,args.out)
    (args.out/"diagnostic.json").write_text(json.dumps(report,default=str,ensure_ascii=False,indent=2),encoding="utf-8")
    print(report["account"]["cash"],report["rejections"]["coverage"])

