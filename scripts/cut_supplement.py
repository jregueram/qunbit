"""Aggregate independent counters and FX spend without materializing any identifying information."""
import argparse
from contextlib import ExitStack
from decimal import Decimal as D
import json
from pathlib import Path

from scripts.paper_cut import describe,read_cut,require


def summary(root,book):
    epoch,cut,start=book["epoch"],book["cut"],book["start"]
    with ExitStack() as stack:
        paper,roles,advice=[read_cut(root,stack,k,cut) for k in ("paper_v2","agents","agent-advisory")]
        n,low,dd,frac=paper.execute("""SELECT count(*),min(equity_minor),max(peak_minor-equity_minor),
              max((peak_minor-equity_minor)*1.0/peak_minor) FROM native_risk_observations
              WHERE epoch_sha=? AND at BETWEEN ? AND ?""",(epoch,start,cut)).fetchone()
        split=paper.execute("""SELECT count(*),sum(first_usd IS NOT NULL AND rest_usd IS NOT NULL)
             FROM native_exit_split_marks m JOIN native_order_fills f ON m.receipt=f.request_id
             WHERE checked BETWEEN ? AND ? AND json_extract(f.receipt,'$.epoch_sha256')=?""",
             (start,cut,epoch)).fetchone()
        spend=D(0)
        receipt_ids={t[k]["receipt_sha"] for t in book["trades"] for k in ("entry","order")}
        for digest,raw in paper.execute("""SELECT digest,receipt FROM native_order_fills
            WHERE json_extract(receipt,'$.epoch_sha256')=? AND json_extract(receipt,'$.at')<=?""",(epoch,cut)):
            require(digest in receipt_ids,"missing_trade")
            receipt_ids.remove(digest)
            x=json.loads(raw)
            if x["fill"]["currency"]!="USD":
                v=x["usd_conversion"]
                amount=D(v["level"])*D(v["quantity"])*(-1 if v["side"]=="buy" else 1)
                spend+=amount-D(v["delta_usd"])
        require(not receipt_ids,"missing_receipt")
        cycles=[t["entry"]["cycle"] for t in book["trades"]]
        exact=[roles.execute("SELECT count(*) FROM reviews WHERE cycle=?",(cycle,)).fetchone()[0]
               for cycle in cycles]
        activity=advice.execute("""SELECT role,actual_model,finished-started,finished-unixepoch(source_at,'subsec')
               FROM role_receipts WHERE finished BETWEEN ? AND ? AND state='completed'""",(start,cut)).fetchall()
        return dict(cut=cut,observations=n,min_minor=low,drawdown_minor=dd,drawdown_fraction=frac,
            total_fx_spend_including_fee_usd=str(spend),split_marks=split[0],split_both=split[1],
            reviews_remaining_by_buy=exact,completed=len(activity),specialists=len({a[0] for a in activity}),
            latency_s=describe(x[2] for x in activity),source_age_s=describe(x[3] for x in activity if x[3] is not None and x[3]>=0),
            missing_or_future_age=sum(x[3] is None or x[3]<0 for x in activity))


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("root",type=Path)
    parser.add_argument("book",type=Path)
    args=parser.parse_args()
    print(json.dumps(summary(args.root,json.loads(args.book.read_bytes())),indent=2))
