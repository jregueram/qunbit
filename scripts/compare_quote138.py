"""Run as python -m scripts.compare_quote138 DATA_DIRECTORY. Read-only."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sqlite3
from contextlib import closing
from learning.quote_forecast138 import project
from paper_trading.forward_capture import _native_outcomes


def reader(db):
    seen = set()
    for symbol, slot, frozen, received, raw, settled in db.execute("""
        SELECT symbol,p.slot,p.frozen,o.received,p.payload,o.payload
        FROM predictions p JOIN outcomes o USING(trial,slot)
        JOIN trials t ON p.trial=t.id WHERE p.slot<1797391800
        ORDER BY p.slot,t.symbol,p.frozen"""):
        pred, out = json.loads(raw), json.loads(settled)
        e, v = pred["evidence"], out["evidence"]
        q = e["quote"]
        if not (slot <= frozen < slot+300 <= received and v["publication_at"] == slot+300
                and pred["trained_through"] <= slot
                and max(q["observed_at"],q["bid_at"],q["ask_at"]) <= frozen):
            continue
        if (symbol, slot) in seen:
            raise ValueError("duplicate market window")
        seen.add((symbol, slot))
        views = project(e["native_close"],q["bid"],q["ask"],
                        pred["candidates"]["hybrid"]["predicted_return"])
        yield symbol, slot, received, views, out["market_return"], e, v


def evaluate(rows):
    if not rows:
        return {"n": 0}
    out = {"n": len(rows), "windows": len(set(x[1] for x in rows)),
           "sources": dict(Counter(x[0].split(":")[0] for x in rows))}
    for model in ("base","midpoint","flat","anchor"):
        errors, net = [], []
        correct = candidates = 0
        for _, _, _, views, actual, e, v in rows:
            estimate = views[model]
            errors.append(10000*(estimate-actual))
            correct += int(estimate*actual > 0)
            # Illustrative independent entry screen, never a portfolio simulation.
            if estimate-views["midpoint"] <= 2.5*e["fee_one_way"]:
                continue
            candidates += 1
            if "native_cost" not in e:
                continue
            result = _native_outcomes(dict(e,targets={"ticket":1.}),v["quote"],v["fee_one_way"])
            if result and result["ticket"]["fill_ratio"] > 0:
                t = result["ticket"]
                net.append(10000*(t["gross_return"]-t["spread"]-t["commission"]-t["slippage"]))
        out[model] = dict(mae_bps=round(sum(map(abs,errors))/len(errors),3),
                          rmse_bps=round((sum(x*x for x in errors)/len(errors))**.5,3),
                          sign_hits=correct,screened=candidates,fillable=len(net),
                          positive=sum(x>0 for x in net),
                          mean_net_bps=round(sum(net)/len(net),3) if net else None)
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory",type=Path)
    path = parser.parse_args().directory/"forward-model-native-v94.sqlite3"
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri()+"?mode=ro",uri=True)) as db:
        data = list(reader(db))
    print(json.dumps(dict(train_n=sum(x[2]<1797282600 for x in data),
                          validation=evaluate([x for x in data if 1797282600<=x[1] and x[2]<1797336900]),
                          test=evaluate([x for x in data if x[1]>=1797336900]))))
