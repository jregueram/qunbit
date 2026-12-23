"""Descriptive paper replay by inventory interval. No hindsight-priced fills."""
import json
import sqlite3
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
from paper_trading.native_epoch_execution import NativeEpochExecutor, replay_integrity
from paper_trading.native_position_protection import target_reached
from paper_trading.v2_market import stamp


def compare(db):
    epoch, plan = NativeEpochExecutor.epoch(db)
    replay_integrity(db, epoch, plan)
    if plan.get("kind") != "native_owner_fresh_paper_v1":
        raise ValueError("Requires a clean-start paper campaign")
    inventory = {}
    out = []
    for raw, in db.execute("SELECT receipt FROM native_order_fills ORDER BY rowid"):
        r = json.loads(raw)
        assert r["epoch_sha256"] == epoch
        f = r["fill"]
        market = f["market"]
        qty = D(f["quantity"])
        held, start, key = inventory.get(market, (D(0), None, None))
        if held and f["side"] == "sell":
            marks = [(t, D(b), D(v)) for t, b, v in db.execute(
                """SELECT checked,basis_usd,profit_usd FROM native_exit_marks
                   WHERE receipt=? AND checked BETWEEN ? AND ? ORDER BY checked""",
                (key, start, r["at"]))]
            hit = next((i for i, (_, b, v) in enumerate(marks) if target_reached(b, v)), None)
            # Stress observation only. The next mark is never a decision input.
            following = marks[hit+1] if hit is not None and hit+1 < len(marks) else None
            final = marks[-1] if marks and held == qty and r["at"]-marks[-1][0] <= 10 else None
            out.append(dict(market=market, opened=stamp(start), sold=stamp(r["at"]),
                            full=held == qty, marks=len(marks),
                            first_target=stamp(marks[hit][0]) if hit is not None else None,
                            target_usd=marks[hit][2] if hit is not None else None,
                            next_mark_usd=following[2] if following else None,
                            final_mark_usd=final[2] if final else None))
        inventory[market] = (held+(qty if f["side"]=="buy" else -qty), r["at"], r["request_id"])
    return out


if __name__ == "__main__":
    import sys
    uri = Path(sys.argv[1]).resolve(strict=True).as_uri()+"?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        print(json.dumps(compare(db), default=str, indent=2))
