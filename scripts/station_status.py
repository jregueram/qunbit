"""Inspect the one native paper authority. Never create an order or a session."""
from datetime import datetime, timezone
from pathlib import Path
import argparse
import json
import sqlite3
import time

from backend import station


def verify(root, now):
    snapshot=station.snapshot(root)
    start=snapshot.get("deployed")
    if type(start) not in (float,int) or not 0<start<=now:
        raise ValueError("missing_deployment_stamp")
    current=station.paper(root,start,now)
    first=current["first_after_update"]
    report=dict(as_of=datetime.fromtimestamp(now,timezone.utc).isoformat(),revision=station.REVISION,
                epoch=current["epoch_sha256"],mode=current["mode"],halted=current["halted"],
                cycle=current["last_cycle"],ledger=current["ledger"],first=first,
                observations=current["observations"],state="waiting")
    if first:
        report["state"]="verified" if first["decision"].get("verified") else "review_decision"
    elif current["halted"]:
        report["state"]="halted"
    elif not (0<=now-snapshot.get("at",0)<150 and 0<=now-(current["finished"] or 0)<150):
        report["state"]="stale"
    elif snapshot.get("error"):
        report["state"]="observer_error"
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data",type=Path,default=Path("data/qunbit-v02"))
    parser.add_argument("--wait-first",action="store_true")
    args=parser.parse_args()
    epoch=None
    while True:
        try:
            row=verify(args.data,time.time())
        except (OSError,sqlite3.Error,TypeError,ValueError,KeyError,RuntimeError) as exc:
            print(json.dumps(dict(state="unavailable",error=type(exc).__name__)),flush=True)
            return 2
        if epoch is None:
            epoch=row["epoch"]
        if epoch!=row["epoch"]:
            print(json.dumps(dict(state="epoch_changed")),flush=True)
            return 2
        if not args.wait_first or row["state"]!="waiting":
            print(json.dumps(row,indent=2),flush=True)
            return 0 if row["state"] in ("waiting","verified") else 2
        time.sleep(15)


if __name__=="__main__":
    raise SystemExit(main())
