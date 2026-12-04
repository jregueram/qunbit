"""Measure an independent paper session: live public feed or deterministic offline load."""

import argparse
import json
import math
import tempfile
import time
from datetime import datetime
from decimal import Decimal as D
from pathlib import Path

from agents.registry import Registry
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import PAIRS, Book, stamp


class ReplayedBooks:
    source = "Carga de prueba controlada. Libros artificiales."

    def __init__(self):
        self.i = 0
        self.t0 = int(time.time() // 300) * 300

    def now(self):
        return self.t0 + self.i

    def warmup(self):
        end = int(self.now() // 300) * 300
        prices = dict(zip(PAIRS, ("50000", "2000", ".9", ".8"), strict=True))
        return {
            a: [
                (end - i * 300, str(D(price) * D(str(1 + 0.005 * math.sin(-i)))))
                for i in reversed(range(32))
            ]
            for a, price in prices.items()
        }

    def snapshot(self):
        self.i += 1
        factor = D(str(1 + 0.005 * math.sin(self.i / 4)))

        def book(price):
            bid = D(price) * factor
            return Book(bid, bid * D("1.0001"), D(10), D(10), self.now(), self.now())

        return {
            a: book(p)
            for a, p in zip(PAIRS, ["50000", "2000", ".9", ".8"], strict=True)
        }


def measure(directory, public, *, seconds=40, iterations=100):
    # This isolated laboratory benchmark evaluates the CPU circuit for
    # reproducible counterfactuals and never submits a job to IBM.
    registry = Registry(directory / "agents.sqlite3", quantum_profile="local_research")
    started = time.perf_counter()
    if public:
        registry.enable_public_sources()
        engine = Engine(directory, registry)
        try:
            engine.start()
            time.sleep(seconds)
            observed_feed = engine.feed.health()
            news = registry.news()
        finally:
            engine.close()
            registry.close()
        # Stop the writer before reading any totals. The capture callback remains
        # active until close returns and the final transaction has completed.
        state = engine.state()
        stats = engine.stats()
        state["feed_health"] = observed_feed
    else:
        feed = ReplayedBooks()
        # Explicit availability fixture used only for CPU/SQLite cost measurement.
        news = {"fresh": True, "source": "asunción de ensayo offline"}
        registry.news = lambda now=None: news
        engine = Engine(directory, registry, feed=feed, clock=feed.now)
        for _ in range(iterations):
            engine.step()
        state = engine.state()
        stats = engine.stats()
    elapsed = time.perf_counter() - started
    orders = engine.orders(5000)
    if any(
        max(
            datetime.fromisoformat(o[k])
            for k in ("bid_at", "ask_at", "received_at")
            if o.get(k)
        )
        > datetime.fromisoformat(o["at"])
        for o in orders
    ):
        raise RuntimeError("Una ejecución precede al libro o a su recepción")
    file_bytes = engine.db.stat().st_size
    return {
        "source": state["source"],
        "mode": "paper",
        "measured_at": stamp(time.time()),
        "elapsed_s": round(elapsed, 3),
        "cycles": state["cycle"],
        "decisions": state["cycle"] * len(PAIRS),
        "fills": state["fill_count"],
        "decisions_per_elapsed_s": round(state["cycle"] * len(PAIRS) / elapsed, 3),
        "fills_per_elapsed_s": round(state["fill_count"] / elapsed, 3),
        "news_fresh": news["fresh"],
        "feed_health": state.get("feed_health"),
        "last_cycle_ms": state["last_cycle_ms"],
        "throughput_window": stats["throughput"],
        "equity_chf": state["equity_chf"],
        "fees_chf": state["fees_chf"],
        "buys": sum(o["side"] == "buy" for o in orders),
        "sells": sum(o["side"] == "sell" for o in orders),
        "roles_with_successful_work": sum(r["runs"] > 0 and r["status"] == "funcional" for r in registry.list()),
        "quantum": state["quantum"],
        "last_error": state["last_error"],
        "chronologically_validated_fills": len(orders),
        "paper_database_bytes": file_bytes,
        "lifetime": stats["lifetime"],
        "sample": orders[:2],
    }


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--public", action="store_true")
    cli.add_argument(
        "--seconds", type=int, default=40, choices=range(5, 301), metavar="5..300"
    )
    cli.add_argument(
        "--iterations", type=int, default=64, choices=range(2, 1001), metavar="2..1000"
    )
    args = cli.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        result = measure(
            Path(tmp), args.public, seconds=args.seconds, iterations=args.iterations
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
