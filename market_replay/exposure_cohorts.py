"""Five-minute mark-outs for de-duplicated paper buys and contemporaneous tracked peers."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from decimal import Decimal as D
import json
from pathlib import Path
from statistics import median
import time

from paper_trading.v2_market import stamp
from scripts.morning_paper import ro


def audit(path, cutoff):
    with closing(ro(path)) as db:
        db.execute("BEGIN")
        fills = list(
            db.execute(
                """SELECT market_key,wallet_asset,at,receipt FROM market_fills
            WHERE origin='automatic' AND side='buy' AND at<=? ORDER BY at,rowid""",
                (cutoff,),
            )
        )
        history = db.execute(
            """SELECT wallet_asset,recorded_at,price,native_book,fx_book
            FROM market_mark_history WHERE recorded_at<=? ORDER BY recorded_at,first_cycle""",
            (cutoff,),
        )
        tape = defaultdict(list)
        for r in history:
            stamp_at = r["recorded_at"]
            legs = [json.loads(r["native_book"])]
            if r["fx_book"]:
                legs.append(json.loads(r["fx_book"]))
            if all(
                0 <= stamp_at - float(b[t]) <= 60
                for b in legs
                for t in ("bid_at", "ask_at", "received_at")
            ):
                tape[r["wallet_asset"]].append((stamp_at, D(r["price"])))
        meta = {
            r[0]: (r[1].split(":", 1)[0], r[2], r[3])
            for r in db.execute(
                "SELECT wallet_asset,market_key,kind,label FROM market_instruments"
            )
        }
    dates = {key: [t for t, _ in vals] for key, vals in tape.items()}

    def quote(key, at, forward):
        samples = tape.get(key)
        if not samples:
            return None
        idx = (
            bisect_left(dates[key], at) if forward else bisect_right(dates[key], at) - 1
        )
        if 0 <= idx < len(samples) and abs(samples[idx][0] - at) <= 60:
            return samples[idx][1]
        return None

    counts = Counter()
    seen = set()
    moves, gaps, controls = [], [], []
    cohort_returns = defaultdict(list)
    for r in fills:
        key, at = r["wallet_asset"], r["at"]
        counts["recorded_buys"] += 1
        group = int(at // 300)
        if (key, group) in seen:
            continue
        seen.add((key, group))
        counts["distinct_market_cohorts"] += 1
        if at + 360 > cutoff or key not in meta:
            continue
        counts["mature"] += 1
        receipt = json.loads(r["receipt"])
        book = receipt.get("book") or {}
        if not all(
            t in book and 0 <= at - float(book[t]) <= 60
            for t in ("received_at", "bid_at", "ask_at")
        ):
            continue
        mark = quote(key, at + 300, True)
        if mark is None:
            continue
        initial = (D(str(book["bid"])) + D(str(book["ask"]))) / 2
        ret = float(mark / initial - 1) * 10000
        moves.append(ret)
        venue, kind, base = meta[key]
        peers = [
            k
            for k in tape
            if k != key
            and k in meta
            and meta[k][:2] == (venue, kind)
            and meta[k][2] != base
            and quote(k, at, False) is not None
        ]
        counts["eligible_peer_marks"] += len(peers)
        pool = []
        for name in peers:
            mid = quote(name, at + 300, True)
            if mid is not None:
                pool.append(float(mid / quote(name, at, False) - 1) * 10000)
        counts["observed_peer_exits"] += len(pool)
        if len(pool) >= 2:
            ref = median(pool)
            controls.append(ref)
            gaps.append(ret - ref)
            cohort_returns[group].append(ret - ref)

    def describe(sequence):
        return dict(
            n=len(sequence),
            median_bp=round(median(sequence), 3) if sequence else None,
            negative=sum(x < 0 for x in sequence),
        )

    return dict(
        cutoff_utc=stamp(cutoff),
        counts=dict(counts),
        bought_midpoint=describe(moves),
        peer_midpoint=describe(controls),
        bought_minus_peer=describe(gaps),
        equal_time_buckets=describe(
            [median(values) for values in cohort_returns.values()]
        ),
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--data", type=Path, default=Path("data/qunbit-v02"))
    cli.add_argument("--asof", help="UTC ISO cutoff (requires offset)")
    args = cli.parse_args()
    if args.asof:
        t = datetime.fromisoformat(args.asof)
        if t.utcoffset() is None:
            cli.error("An explicit UTC offset is required")
        cutoff = t.timestamp()
    else:
        cutoff = time.time()
    print(json.dumps(audit(args.data / "paper_v2.sqlite3", cutoff), indent=2))
