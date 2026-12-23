"""Reproducible risk comparison on paired prospective rows, not portfolio P&L."""
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
import sqlite3
import sys
from scripts.compare_quote138 import reader
from paper_trading.forward_capture import _native_outcomes
from learning.quote_forecast138 import entry_budget


def compare(rows):
    changed = selected = missing = observed = 0
    paired = []
    for _, slot, _, views, _, e, v in rows:
        book = SimpleNamespace(received_at=e["quote"]["observed_at"], **e["quote"])
        signal = dict(source_at=slot, input_digest=e["data_sha256"], method="ridge_pqfm_cpu",
                      forecast_used=views["base"], forecast=dict(classical_prediction=e["raw_forecasts"]["ridge"]["predicted_return"]))
        budget = entry_budget(signal, slot, e["native_close"], book, book.observed_at, e["fee_one_way"])
        if budget is None:
            continue
        observed += 1
        if not 0.75 <= budget["factor"] <= 1:
            raise ValueError("outside risk policy")
        if views["base"]-views["midpoint"] <= 2.5*e["fee_one_way"]:
            continue
        selected += 1
        changed += budget["factor"] < 1
        result = _native_outcomes(dict(e,targets={"a":1.,"b":budget["factor"]}),v["quote"],v["fee_one_way"])
        if result is None or any(t["fill_ratio"]<=0 for t in result.values()):
            missing += 1
            continue
        def net(t):
            return 10000*(t["gross_return"]-t["spread"]-t["commission"]-t["slippage"])
        paired.append((net(result["a"]),net(result["b"])))
    return dict(observed=observed,screened=selected,reduced=changed,noncomparable=missing,
                pairs=len(paired),mean_net_bps=[round(sum(s)/len(s),3) for s in zip(*paired)])


if __name__=="__main__":
    path=Path(sys.argv[1])/"forward-model-native-v94.sqlite3"
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri()+"?mode=ro",uri=True)) as db:
        data=list(reader(db))
    print("validation", compare(x for x in data if 1797282600<=x[1] and x[2]<1797336900))
    print("test",compare(x for x in data if x[1]>=1797336900))
