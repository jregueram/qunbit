"""Read the current sealed native paper epoch, not the archived CHF export."""
from pathlib import Path
from contextlib import closing
from collections import Counter
import json,sqlite3
from decimal import Decimal as D

def collect(directory):
    directory=Path(directory);path=directory/"paper_v2.sqlite3"
    if not path.is_file():return None
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='native_epoch'").fetchone():return None
        row=db.execute("SELECT plan_sha,plan_json,state FROM native_epoch WHERE id=1").fetchone()
        if not row or row[2]!="operational_paper":return None
        epoch,raw,_=row;plan=json.loads(raw)
        ready=db.execute("SELECT 1 FROM sqlite_master WHERE name='native_runtime_cycles'").fetchone()
        cycles=db.execute("SELECT finished,equity_usd FROM native_runtime_cycles WHERE epoch_sha=? AND finished IS NOT NULL AND equity_usd IS NOT NULL AND status='observed' ORDER BY id DESC LIMIT 501",(epoch,)).fetchall() if ready else []
        opening=D(str(plan["equity_usd_bid_mark"])) if plan.get("equity_usd_bid_mark") is not None else None
        window_includes_opening = len(cycles) <= 500
        cycles = cycles[:500]
        equity=D(cycles[0][1]) if cycles else None
        fees={"USD":D(0),"USDT":D(0)};sides=Counter();position=Counter()
        from paper_trading.native_cutover_preflight import fingerprint
        for digest,raw in db.execute("SELECT digest,receipt FROM native_order_fills ORDER BY rowid"):
            receipt=json.loads(raw)
            if fingerprint(receipt)!=digest:raise ValueError("unreconciled native receipt")
            if receipt["epoch_sha256"] != epoch:
                continue
            f=receipt["fill"]
            if f["currency"] not in fees:raise ValueError("foreign settlement in native ledger")
            fees[f["currency"]]+=D(f["fee"]);sides[f["side"]]+=1
            key=f["market"];position[key]+=D(f["quantity"])*(1 if f["side"]=="buy" else -1)
        from paper_trading.native_cash_allocation95 import receipt
        allocation=receipt(db)
        if allocation:fees["USD"]+=D(allocation["fee_usd"])
        screens=Counter()
        for raw, in (db.execute("SELECT body FROM native_runtime_cycles WHERE epoch_sha=? ORDER BY id DESC LIMIT 200",(epoch,)) if ready else ()):
            screens.update(x.get("status","unknown") for x in json.loads(raw).get("results",[]))
        peak = D(cycles[-1][1]) if cycles else None
        if peak is not None and window_includes_opening and opening is not None:
            peak = max(peak, opening)
        dd=D(0)
        if peak is not None:
            for _,v in reversed(cycles):
                v=D(v);peak=max(peak,v)
                if peak>0:dd=max(dd,1-v/peak)
        latest=cycles[0][0] if cycles else None
        financial={"status":"measured" if equity is not None else "unavailable","reference":"USD","epoch":epoch,
            "as_of":latest,"opening_equity_usd":float(opening) if opening is not None else None,
            "equity_usd":float(equity) if equity is not None else None,
            "net_pnl_usd":float(equity-opening) if equity is not None and opening is not None else None,
            "operations":sum(sides.values()),"buys":sides["buy"],"sells":sides["sell"],
            "open_positions":db.execute("SELECT COUNT(*) FROM native_positions WHERE units>0").fetchone()[0],
            "fees_by_currency":{k:str(v) for k,v in fees.items()},
            "drawdown_pct_recent":float(dd*100) if peak is not None else None,
            "drawdown_scope":"last 500 observed cycles; not lifetime",
            "screen_outcomes_recent":dict(screens)}
    experiments={"trials":0,"predictions":0,"outcomes":0,"external_learning_samples":0}
    f=directory/"forward-model-native-v94.sqlite3"
    if f.is_file():
        with closing(sqlite3.connect(f.resolve().as_uri()+"?mode=ro",uri=True,timeout=.25)) as db:
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for name in ("trials","predictions","outcomes","external_learning_samples"):
                experiments[name]=db.execute("SELECT count(*) FROM "+name).fetchone()[0] if name in tables else 0
    from learning.hybrid_tournament_v93 import report
    tournament=report(directory)
    # Restricted physical results and provider payloads never flow into this evidence.
    experiments["hybrid_shadow"]={k:tournament.get(k) for k in ("episodes","models","operational_observations","calibration","usdt_research")}
    from learning.native_horizons95 import report as horizons
    from learning.timed_probes import filter_outcomes
    experiments["entry_filter_outcomes"]=filter_outcomes(directory)
    experiments["long_horizons"]=horizons(directory)
    from learning.securities_research98 import status as securities_status
    securities=securities_status(directory)
    experiments["securities_research"]={k:securities.get(k) for k in ("scope","execution_authority","observed_instruments","forecasts","matured")}
    # Only non-account research aggregates, not credentials or balances.
    alpaca=securities.get("alpaca") or {}
    experiments["securities_research"]["alpaca"]={k:alpaca.get(k) for k in ("environment","feed","state","symbols_observed","fresh_symbols","research","execution_authority")}
    return {"financial":financial,"experiments":experiments,"quantum":{},
            "evidence_scope":"native_paper_epoch_and_local_shadow_only"}


def public_status(directory):
    """Bounded read-only UI metrics; not an inference or proof of profitability."""
    p=Path(directory);result={}
    for name in ("forward-model-native-v94.sqlite3","ai-learning.sqlite3","agent-advisory.sqlite3"):
        path=p/name
        if not path.is_file():continue
        try:
            with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.1)) as db:
                tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if name.startswith("forward"):
                    for t in ("trials","predictions","outcomes","external_learning_samples"):
                        result[t]=db.execute("SELECT count(*) FROM "+t).fetchone()[0] if t in tables else 0
                elif name=="ai-learning.sqlite3":
                    if "studies" in tables:
                        result["studies"],result["latest_study"]=db.execute("SELECT count(*),max(created) FROM studies").fetchone()
                    if "cooperative_worker_status" in tables:
                        row=db.execute("SELECT state,checked,error_type FROM cooperative_worker_status WHERE singleton=1").fetchone()
                        if row:result["worker"]={"state":row[0],"checked":row[1],"error":row[2]}
                elif "study_inputs" in tables:
                    result["role_inputs"],result["studied_roles"]=db.execute("SELECT count(*),count(DISTINCT role) FROM study_inputs").fetchone()
        except sqlite3.Error:
            result["temporarily_unavailable"]=True
    from learning.native_horizons95 import report as horizons
    result["long_horizons"]=horizons(directory)
    return result
