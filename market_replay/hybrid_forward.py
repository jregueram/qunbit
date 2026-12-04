"""Freeze a shadow forecast before the next Coinbase five-minute close, then settle it."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time
from urllib.request import Request, urlopen

from market_replay.hybrid_validation import ROOT, SYMBOL
from paper_trading.hybrid_allocation import _forecast, _live_weight

OUT = ROOT / "docs/integracion/validacion-forward"
BASE = "https://api.exchange.coinbase.com/products/BTC-USD/"


def public(path):
    with urlopen(Request(BASE+path, headers={"User-Agent":"Qunbit academic forward study"}),timeout=10) as req:
        return json.load(req)


def bbo(now):
    x=public("ticker")
    ts=datetime.fromisoformat(x["time"]).timestamp()
    bid,ask=float(x["bid"]),float(x["ask"])
    if not 0 <= time.time()-ts <= 5 or not 0<bid<=ask:
        raise ValueError("No current quote")
    return dict(bid=bid,ask=ask,trade_at=ts,requested_at=now,received_at=time.time())


def write_once(path, record):
    body=json.dumps(record,indent=2,allow_nan=False)+"\n"
    with path.open("x", encoding="utf-8") as file:
        file.write(body)
    print(path,flush=True)


def freeze():
    now=time.time()
    cutoff=int(now//300)*300
    raw=public("candles?granularity=300")
    rows=sorted((r[0]+300,r[4]) for r in raw if r[0]+300 <=cutoff)[-142:]
    if [t for t,_ in rows] != list(range(cutoff-141*300,cutoff+1,300)):
        raise ValueError("Contiguous closed bars unavailable")
    forecast=_forecast(dict(symbol=SYMBOL,points=rows))
    entry=bbo(time.time())
    if entry["received_at"]>=cutoff+300:
        raise ValueError("Target candle already closed")
    costs=.001+(entry["ask"]-entry["bid"])/(entry["ask"]+entry["bid"])
    weights={name:_live_weight(forecast["forecast"][field],forecast["variance"],
                                forecast["risk_aversion"],0.,costs)
             for name,field in (("hybrid","combined_return_prediction"),("ridge","classical_prediction"))}
    OUT.mkdir(exist_ok=True)
    write_once(OUT/f"{cutoff}-decision.json",dict(source=BASE, points=rows, cutoff=cutoff,
        target_close=cutoff+300, entry=entry, forecasts=forecast, weights=weights,
        fee_fraction=.001,slippage_fraction=.0005,physical=False,authority="shadow_only"))


def settle(path):
    d=json.loads(path.read_bytes())
    if time.time()<d["target_close"]:
        raise ValueError("Unmatured target")
    raw=public("candles?granularity=300")
    rows=[r for r in raw if r[0]==d["cutoff"]]
    if len(rows)!=1:
        raise ValueError("Missing or duplicate label")
    actual=rows[0][4]/d["points"][-1][1]-1
    # A late live exit is recorded separately from the precise candle close label.
    exit_quote=bbo(time.time())
    buy=d["entry"]["ask"]*(1+d["slippage_fraction"])*(1+d["fee_fraction"])
    sell=exit_quote["bid"]*(1-d["slippage_fraction"])*(1-d["fee_fraction"])
    returns={name:weight*(sell/buy-1) for name,weight in {**d["weights"],"hold":1.,"cash":0.}.items()}
    write_once(path.with_name(path.name.replace("decision","outcome")),dict(
        decision_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),bar=rows[0],
        close_return=actual,exit=exit_quote,exit_delay_seconds=exit_quote["received_at"]-d["target_close"],
        paper_returns=returns, valuation="market_quote_after_maturity_no_depth_confirmation"))


if __name__=="__main__":
    cli=argparse.ArgumentParser()
    cli.add_argument("--settle",type=Path)
    args=cli.parse_args()
    settle(args.settle) if args.settle else freeze()
