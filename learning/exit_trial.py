"""Prospective paired paper exits. Run from the HP with python -m learning.exit_trial."""
import json
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from learning.native_exit_variants import confirmed_loss_replay

# Freeze before enrollment. Historical MCN and RAIN are development cases.
START = 1797250563
HORIZON = 900
POLICY = "exit_pair_v1"


def compare(points, basis):
    peak = 0
    signal = None
    gain_exit = None
    for at, full, _, _ in points:
        if signal is not None and 0 < at - signal <= 60:
            gain_exit = full
            break
        peak = max(peak, full)
        signal = at if peak >= .02 * basis and full <= peak / 2 else None
    loss_exit = confirmed_loss_replay(points, basis)["net_usd"]
    hold = points[-1][1]
    return (hold if gain_exit is None else gain_exit,
            hold if loss_exit is None else loss_exit, hold)


def report(db, now):
    rows = db.execute("SELECT request_id,receipt FROM native_order_fills ORDER BY rowid")
    holdings = defaultdict(lambda: 0)
    from decimal import Decimal
    from paper_trading.v2_market import SCALE
    opened = {}
    episodes = []
    for rid, raw in rows:
        rec = json.loads(raw)
        if rec["at"] > now:
            continue
        fill = rec["fill"]
        market = fill["market"]
        if market in opened:
            episodes.append((*opened.pop(market), rec["at"]))
        if fill["side"] == "buy" and not holdings[market] and rec["at"] >= START:
            opened[market] = (rid, market, rec["at"])
        sign = 1 if fill["side"] == "buy" else -1
        holdings[market] += sign * int(Decimal(fill["quantity"]) * SCALE)
    episodes.extend((*entry, None) for entry in opened.values())
    result = []
    for rid, market, start, change in episodes:
        entry = dict(receipt=rid, market=market, opened=start)
        result.append(entry)
        end = start + HORIZON
        if change is not None and change < end:
            entry["state"] = "inventory_changed_before_horizon"
            continue
        if now < end + 60:
            entry["state"] = "pending"
            continue
        marks = db.execute("SELECT checked,basis_usd,profit_usd FROM native_exit_marks "
                           "WHERE receipt=? AND checked>=? AND checked<=? ORDER BY checked",
                           (rid,start,min(end+60, change if change is not None else end+60))).fetchall()
        points = []
        prev = start
        for at, basis, pnl in marks:
            if at - prev > 60:
                break
            points.append((at,float(pnl),None,None))
            prev = at
            if at >= end:
                break
        if not points or prev < end:
            entry["state"] = "incomplete_book_coverage"
            continue
        gain, loss, hold = compare(points,float(basis))
        entry.update(state="paired", giveback_net_usd=gain, loss_net_usd=loss, hold_net_usd=hold)
    # Fixed first 40 complete cases; last 20 are a separate confirmation block.
    paired = [r for r in sorted(result,key=lambda r:r["opened"]) if r["state"]=="paired"]
    winner = None
    if len(paired) >= 40:
        for name, rival in (("giveback","loss"),("loss","giveback")):
            def passes(block):
                key = name+"_net_usd"
                differences = [r[key]-r[rival+"_net_usd"] for r in block]
                return (sum(differences)>0 and sum(x>0 for x in differences)>=15
                        and sum(r[key]-r["hold_net_usd"] for r in block)>0)
            if passes(paired[:20]) and passes(paired[20:40]):
                winner = name
    return dict(policy=POLICY, start=START, positions=result, complete=len(paired),
                qualified_for_paper_review=winner)


def snapshot(directory):
    with closing(sqlite3.connect((directory/"paper_v2.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        return report(db,time.time())


def observe(directory):
    from backend.authority import exclusive
    with exclusive(directory/"exit-pair-observer"):
        output = directory/"exit-pair-latest.json"
        while True:
            try:
                result = snapshot(directory)
                result["checked"] = time.time()
                temporary = output.with_suffix(".tmp")
                temporary.write_text(json.dumps(result,allow_nan=False),encoding="utf-8")
                temporary.replace(output)
            except (OSError, sqlite3.OperationalError):
                time.sleep(10)
                continue
            time.sleep(60)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--observe",action="store_true")
    directory = Path("data/qunbit-v02")
    if parser.parse_args().observe:
        observe(directory)
    else:
        print(json.dumps(snapshot(directory),indent=2))
