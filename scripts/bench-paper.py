"""Reproduce the local paper latency measurement in a fresh temporary database."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
from statistics import median
import sys
import tempfile
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.ledger import Ledger


def measure(count, workers):
    with tempfile.TemporaryDirectory() as root:
        db = Ledger(Path(root) / "benchmark.sqlite")

        def place(i):
            start = perf_counter()
            db.demo(f"request-{i}")
            return (perf_counter() - start) * 1000

        start = perf_counter()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            times = sorted(pool.map(place, range(count)))
        elapsed = perf_counter() - start
        state = db.state()
        if state["order_count"] != count:
            raise RuntimeError("decision count mismatch")
        return {
            "source": "synthetic",
            "decisions": count,
            "workers": workers,
            "elapsed_seconds": round(elapsed, 3),
            "decisions_per_second": round(count / elapsed, 2),
            "median_ms": round(median(times), 2),
            "p95_ms": round(times[math.ceil(0.95 * count) - 1], 2),
            "max_ms": round(times[-1], 2),
        }


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--count", type=int, default=128)
    cli.add_argument("--workers", type=int, default=2)
    args = cli.parse_args()
    if not 1 <= args.count <= 1000 or not 1 <= args.workers <= 8:
        cli.error("count 1..1000, workers 1..8")
    print(json.dumps(measure(args.count, args.workers), indent=2))
