"""In-process research context; never trusts a dashboard file for trade authority."""
from pathlib import Path

_live={}
MAX_AGE=90

def publish(directory,report,now):
    rows={}
    for s in report.get("studies",[]):
        if s.get("worker")!="auxiliary" or not 0<=now-s["finished"]<=s["minutes"]*120+1800:
            continue
        rows.setdefault(s["symbol"],[]).append(s)
    _live[Path(directory).resolve()]=(now,rows)

def consult(directory,row,now):
    if row.get("venue")!="kraken" or row.get("quote") not in ("USD","USDT","EUR"):return None
    exact_scope=row.get("quote")=="USD"
    symbol={"BTC":"XBT","XXBT":"XBT","XETH":"ETH","XXRP":"XRP","XLTC":"LTC"}.get(row.get("base"),row.get("base"))
    entry=_live.get(Path(directory).resolve())
    if not entry or not 0<=now-entry[0]<=MAX_AGE:return None
    eligible=[s for s in entry[1].get(symbol,[]) if s["finished"]<=now and s["end"]<=now
              and now-s["end"]<=s["minutes"]*120+1800]
    if not eligible:return None
    # Keep an exact, compact reference. Only a fully replayed, historically
    # qualified candidate with a current long signal may prioritize exploration.
    # No change to trade signal, sizing, risk, exit or order authorization.
    eligible.sort(key=lambda s:(not(s["qualified"] and s["selection_verified"] and s["latest_long"]),-s["finished"],s["job_id"]))
    s=eligible[0]
    support=bool(exact_scope and s["qualified"] and s["selection_verified"] and s["latest_long"])
    return dict(protocol=1,job_id=s["job_id"],result_sha256=s["result_sha256"],
                dataset_sha256=s["dataset_sha256"],symbol=symbol,minutes=s["minutes"],family=s["family"],
                candidate=s["params"],completed=s["finished"],data_end=s["end"],consulted_at=now,
                studies_consulted=len(eligible),historical_qualified=bool(s["qualified"]),
                selection_verified=bool(s["selection_verified"]),latest_long=bool(s["latest_long"]),
                exploration_factor=1.10 if support else 1.0,
                status="historical_support" if support else "no_validated_support" if exact_scope else "cross_quote_context_only",
                exact_market_scope=exact_scope,effect_scope="exploration_only" if exact_scope else "context_only",order_authority=False)
