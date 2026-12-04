"""Audit paired, sealed paper forecasts from a read-only HP snapshot."""
import argparse
import hashlib
import json
import sqlite3
from pathlib import Path
from statistics import mean


def audit(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    records = []
    try:
        for trial, symbol, slot, frozen, received, spec, pred, obs in db.execute("""
            SELECT t.id,t.symbol,p.slot,p.frozen,o.received,t.payload,p.payload,o.payload
            FROM trials t JOIN predictions p ON p.trial=t.id
            JOIN outcomes o ON o.trial=p.trial AND o.slot=p.slot ORDER BY p.slot,t.id
        """):
            plan, prediction, outcome = map(json.loads, (spec, pred, obs))
            maturity = slot + plan["period_seconds"]
            if not (plan["registered_at"] <= slot <= frozen < maturity <= received
                    and prediction["trained_through"] <= frozen):
                raise ValueError(f"Temporal inconsistency in {trial}")
            scores = {}
            for method in ("ridge", "hybrid"):
                value = outcome["candidates"][method]
                costs = sum(value[key] for key in ("commission", "spread", "slippage", "funding", "compute_cost"))
                scores[method] = dict(net=value["gross_return"] - costs,
                    absolute_error=abs(prediction["candidates"][method]["predicted_return"] - outcome["market_return"]))
            records.append(dict(trial=trial, symbol=symbol, slot=slot, frozen=frozen, received=received,
                record_sha256=hashlib.sha256(json.dumps([spec, pred, obs]).encode()).hexdigest(), scores=scores))
    finally:
        db.close()
    return dict(pairs=len(records), distinct_time_slots=len({r["slot"] for r in records}),
        mean_paired_net_difference=mean(r["scores"]["hybrid"]["net"]-r["scores"]["ridge"]["net"] for r in records) if records else None,
        records=records)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    args.report.write_text(json.dumps(audit(args.database), indent=2, allow_nan=False)+"\n", encoding="utf-8")
