"""Read-only comparison of committed forward slots against dated market evidence."""
import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack, closing
import json
from pathlib import Path
import sqlite3

from paper_trading.model_arbiter import digest
from paper_trading.forward_protocol import MAX_LAG, MARKETS, ATTEMPTS, ALPHA, TESTS


def read(root, name):
    return sqlite3.connect((Path(root)/name).resolve().as_uri()+"?mode=ro", uri=True, timeout=.3)


def blocks(db, cutoff):
    """Rows in the same trial are never reassigned to a different revision."""
    for trial, symbol, raw in db.execute("SELECT id,symbol,payload FROM trials ORDER BY rowid"):
        p = json.loads(raw)
        if p["registered_at"]>cutoff:
            continue
        if digest(p)!=trial or symbol!=p["instrument"]:
            raise ValueError("Protocol identity mismatch")
        yield trial, p


def collect(db, cutoff, prefix=None):
    plans = list(blocks(db, cutoff))
    if not plans:
        raise ValueError("No trial available at that cutoff")
    active = max((p for _,p in plans),key=lambda p:p["registered_at"])["model_revision"]
    versions = {p["model_revision"] for _,p in plans}
    match = [rev for rev in versions if rev.startswith(prefix or active)]
    if len(match)!=1:
        raise ValueError("Revision absent or ambiguous")
    chosen = match[0]
    summary = defaultdict(Counter)
    seen, closed, gaps, selected = {}, [], [], []
    for trial,p in plans:
        rev, symbol = p["model_revision"],p["instrument"]
        counts = summary[rev]
        counts["registered"]+=1
        if symbol in seen:
            old = seen[symbol]
            old["superseded_at"] = p["registered_at"]
        entry = dict(trial=trial, symbol=symbol, revision=rev, protocol=p, superseded_at=None)
        seen[symbol] = entry
        selected.append(entry)
    for entry in selected:
        trial,p,rev = entry["trial"],entry["protocol"],entry["revision"]
        counts=summary[rev]
        for slot,end in p["blocks"]:
            if end+MAX_LAG>=cutoff:
                continue
            if entry["superseded_at"] is not None and entry["superseded_at"]<=slot:
                counts["superseded_before_entry"]+=1
                continue
            counts["mature_slots"]+=1
            pred=db.execute("SELECT frozen,payload FROM predictions WHERE trial=? AND slot=? AND frozen<=?",
                            (trial,slot,cutoff)).fetchone()
            outcome=db.execute("SELECT received,payload FROM outcomes WHERE trial=? AND slot=? AND received<=?",
                               (trial,slot,cutoff)).fetchone()
            if outcome and not pred:
                raise ValueError("Outcome without a frozen pair")
            if pred:
                counts["frozen"]+=1
            if outcome:
                counts["measured"]+=1
            if entry["superseded_at"] is not None and entry["superseded_at"]<=end+MAX_LAG:
                counts["superseded_in_window"]+=1
            for phase,row,bound in (("entry",pred,slot),("exit",outcome,end)):
                if not row:
                    continue
                lag=row[0]-bound
                bucket="early" if lag<0 else "on_time" if lag<=55 else "last_5s" if lag<=60 else "late"
                counts[phase+"_"+bucket]+=1
            if rev!=chosen:
                continue
            base = dict(trial=trial,revision=rev,instrument=entry["symbol"],start=slot,end=end,
                        frozen=pred[0] if pred else None,received=outcome[0] if outcome else None,
                        superseded_at=entry["superseded_at"],last_planned_end=p["blocks"][-1][1])
            if not outcome:
                gaps.append(dict(base,phase="exit" if pred else "entry",due=end if pred else slot))
            else:
                closed.append(dict(base,prediction=json.loads(pred[1]),outcome=json.loads(outcome[1])))
    return dict(cutoff_utc=cutoff,revision=chosen,latest_registered_revision=active,
                by_revision=dict(summary),gaps=gaps),closed


def classify(result, bars, operational, wallet, discard=None):
    """Existing observations only. A market cache can establish late data, never a missing fill."""
    missing = result["gaps"]
    if not missing:
        return
    first, last = min(x["due"] for x in missing), max(x["due"] for x in missing)+60
    cutoff = result["cutoff_utc"]
    visits=defaultdict(list)
    activity=Counter()
    for market,t,raw in operational.execute("""SELECT market,at,body FROM operational_observations
                                              WHERE at BETWEEN ? AND ?""",(first,last)):
        bar=int(t//300)*300
        if t<=bar+60:
            visits[(market,bar)].append(json.loads(raw))
            activity[bar]+=1
    wanted=defaultdict(set)
    for x in missing:
        wanted[x["due"]].add(x["instrument"])
    details=defaultdict(list)
    epoch = wallet.execute("SELECT plan_sha FROM native_epoch").fetchone()[0]
    initial = wallet.execute("SELECT min(started) FROM native_runtime_cycles WHERE epoch_sha=?", (epoch,)).fetchone()[0]
    for rowid,started,finished in wallet.execute("""SELECT id,started,finished FROM native_runtime_cycles
          WHERE epoch_sha=? AND finished>=? AND finished<=? AND started<=?""",(epoch,first,cutoff,last)):
        bar=int(finished//300)*300
        if bar not in wanted or started>bar+60:
            continue
        body=json.loads(wallet.execute("SELECT body FROM native_runtime_cycles WHERE id=?",(rowid,)).fetchone()[0])
        for row in body.get("results",[]):
            symbol=row.get("market")
            if symbol not in wanted[bar]:
                continue
            probe=row.get("discard_probe") or {}
            levels=probe.get("levels") or []
            details[(symbol,bar)].append(dict(cycle=str(body.get("signal_cycle")),status=row.get("status"),
                reason=row.get("reason"),finished=finished,inside=bar<=started<=finished<=bar+60,
                first_ask_at=levels[0].get("at") if levels else None,
                source_at=(row.get("forecast") or {}).get("source_at"),
                prefetch=(body.get("forecast_prefetch") or {}).get(symbol)))
    epochs=[x[0] for x in discard.execute("SELECT DISTINCT epoch FROM probes")] if discard else []
    for gap in missing:
        market,t=gap["instrument"],gap["due"]
        stamp=bars.execute("""SELECT known FROM bars WHERE market=? AND close_at=? AND known<=?""",
                           (market,t,cutoff)).fetchone()
        known=stamp[0] if stamp else None
        rows=visits[(market,t)]
        traces=details[(market,t)]
        inside=[r for r in traces if r["inside"]]
        matching=[r for r in rows if r.get("bar")==t]
        market_errors=sorted({str(r.get("reason") or r.get("status")) for r in inside
                              if r["status"] in ("native_market_unavailable","native_bars_stale")})
        ask=[r["first_ask_at"] for r in inside if r["source_at"]==t and r["first_ask_at"] is not None]
        # Before the current wallet epoch only the cross-campaign, observational
        # journals remain. Require exact market, cycle and within 0.1 s of decision.
        shadows=[]
        for v in matching:
            for e in epochs:
                witness=discard.execute("""SELECT entry,decided FROM probes
                        WHERE epoch=? AND cycle=? AND market=? AND decided BETWEEN ? AND ?""",
                        (e,str(v["cycle"]),market,max(t,v["at"]-.1),v["at"])).fetchone()
                if witness:
                    evidence=json.loads(witness[0])
                    levels=evidence.get("levels") or []
                    if levels and levels[0].get("at") is not None:
                        ask.append(levels[0]["at"])
                        shadows.append(dict(cycle=str(v["cycle"]),decided=witness[1],reported=v["at"],
                                            ask_at=levels[0]["at"]))
        reason="unresolved_after_close"
        if gap["superseded_at"] and gap["superseded_at"]<=t+60:
            reason="superseded"
        elif known is None:
            reason="bar_unavailable"
        elif not t<=known<=t+60:
            reason="bar_late" if known>t else "clock_inconsistent"
        elif market_errors and not matching:
            reason="market_error"
        elif not matching:
            reason="no_matching_observation"
        elif ask and max(ask)<t:
            reason="observed_ask_predates_window"
        gap.update(reason=reason, known_at=known, delay_s=None if known is None else round(known-t,3),
                   current_epoch=initial is not None and t>=initial, operational_observations=len(rows),
                   matching_bar=len(matching), all_markets_in_window=activity[t],provider_errors=market_errors,
                   traces=traces,shadow_quotes=shadows,diagnostic_only=True)
    result["by_phase"]={k:dict(Counter(x["reason"] for x in missing if x["phase"]==k))
                        for k in ("entry","exit")}
    result["epoch_started"]=initial
    result["before_current_epoch"]=sum(not x["current_epoch"] for x in missing)
    result["family_plan"]=dict(blocks=12, markets=MARKETS, attempts=ATTEMPTS, tests=TESTS, alpha=ALPHA,
                               successors="only after final planned block, retain failed source")
    result["ineligible_trials"]=sorted(set(x["trial"] for x in missing))
    result["successors"]={x["trial"]:dict(instrument=x["instrument"],
        after=x["last_planned_end"]+MAX_LAG, requires_fresh_data=True,
        status="superseded" if x["superseded_at"] else
               "historical_only" if x["instrument"].endswith("EUR") else "await_budget_and_new_block")
        for x in missing}


def report(root, cutoff, prefix):
    with ExitStack() as stack:
        def db(name):
            return stack.enter_context(closing(read(root,name+".sqlite3")))
        result,closed = collect(db("forward-model-native-v94"),cutoff,prefix)
        classify(result, db("universe-strategy"),db("hybrid-learning-v93"),db("paper_v2"),
                 db("discard-followup"))
    return result


if __name__=="__main__":
    a=argparse.ArgumentParser(description=__doc__)
    a.add_argument("--cut", type=Path, required=True)
    a.add_argument("--at", type=float, required=True)
    a.add_argument("--revision")
    a.add_argument("--out", type=Path, required=True)
    args=a.parse_args()
    data=report(args.cut,args.at,args.revision)
    args.out.write_text(json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False),encoding="utf8")
    print(data["revision"][:8],data["by_revision"][data["revision"]],data.get("by_phase"))
