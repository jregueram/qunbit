"""Capture actual scanner inputs locally and replay them once through the same kernel."""

import argparse
import gzip
import hashlib
import json
import tempfile
from collections import Counter
from pathlib import Path
from threading import local
from time import perf_counter_ns
from unittest.mock import patch

from paper_trading.v2_engine import canon
from agents.quantum_allocation import allocation, buy_cap
from paper_trading.v2_market import Book, D
from paper_trading.v2_measure import measure
from paper_trading.v2_opportunities import scan


def capture(path, seconds):
    path.parent.mkdir(parents=True, exist_ok=True)
    records = []
    quantum_inputs = {}
    trace = local()

    def traced_allocation(inputs):
        summary, metrics = allocation(inputs)
        opinion = metrics["allocation"]
        quantum_inputs[opinion["asof"]] = dict(inputs=inputs, expected_hash=hashlib.sha256(canon(opinion).encode()).hexdigest())
        return summary, metrics

    def traced_cap(opinion, asset, now):
        trace.asof = opinion.get("asof")
        return buy_cap(opinion, asset, now)

    def traced(asset, hist, book, **kwargs):
        decision = scan(asset, hist, book, **kwargs)
        records.append(
            {
                "asset": asset,
                "history": hist,
                "book": book.record(),
                "context": kwargs,
                "quantum_asof": trace.asof,
                "expected_hash": hashlib.sha256(canon(decision).encode()).hexdigest(),
            }
        )
        return decision

    with (
        tempfile.TemporaryDirectory() as tmp,
        patch("paper_trading.v2_engine.scan", traced),
        patch("paper_trading.v2_engine.buy_cap", traced_cap),
        patch("agents.registry.allocation", traced_allocation),
    ):
        live = measure(Path(tmp), True, seconds=seconds)
    if not records:
        raise RuntimeError("No hay cotizaciones públicas que reproducir")
    payload = canon({"live": live, "records": records, "quantum_inputs": quantum_inputs, "quantum_schema": 3}).encode()
    path.write_bytes(gzip.compress(payload, mtime=0))
    return live


def replay(path):
    raw = gzip.decompress(path.read_bytes())
    payload = json.loads(raw)
    durations = []
    evaluated = 0
    feasible = 0
    selected = Counter()
    reasons = Counter()
    opinions = {}
    caps = Counter()
    for at, snapshot in payload.get("quantum_inputs", {}).items():
        version=2 if payload.get("quantum_schema",1)>=3 else 1
        _, metrics = allocation(dict(snapshot["inputs"],model_version=version))
        opinion = metrics["allocation"]
        comparable = opinion
        if payload.get("quantum_schema",1)==1:
            comparable=dict(opinion, assets={asset:{k:v for k,v in row.items()
                if k not in ("mode_probability","runner_up_gap")} for asset,row in opinion["assets"].items()})
        if hashlib.sha256(canon(comparable).encode()).hexdigest() != snapshot["expected_hash"]:
            raise ValueError("El circuito no reproduce su distribución original")
        opinions[at] = opinion
    for r in payload["records"]:
        b = r["book"]
        book = Book(
            *[D(b[k]) for k in ("bid", "ask", "bid_size", "ask_size")],
            b["bid_at"],
            b["ask_at"],
            b.get("received_at"),
        )
        if "quantum_asof" in r:
            at = r["quantum_asof"]
            cap = buy_cap(opinions[at] if at else {}, r["asset"], r["context"]["now"])
            if cap != r["context"]["max_buy_target_pct"]:
                raise ValueError("El techo aplicado no coincide con el circuito anterior")
            caps[str(cap)] += 1
        begin = perf_counter_ns()
        out = scan(r["asset"], r["history"], book, **r["context"])
        durations.append(perf_counter_ns() - begin)
        if hashlib.sha256(canon(out).encode()).hexdigest() != r["expected_hash"]:
            raise ValueError("Resultado diferente del ciclo capturado")
        evaluated += out["candidates"]
        feasible += out["unique_feasible"]
        selected[out["selected"]["side"] if out["selected"] else "hold"] += 1
        reasons.update(out["rejected"])
    durations.sort()
    duration = sum(durations) / 1e9
    return {
        "source": payload["live"]["source"],
        "sha256": hashlib.sha256(raw).hexdigest(),
        "first_at": payload["records"][0]["context"]["now"],
        "last_at": payload["records"][-1]["context"]["now"],
        "capture_duration_s": payload["live"]["elapsed_s"],
        "books_screened": len(durations),
        "configurations_scored": evaluated,
        "unique_feasible_intents": feasible,
        "kernel_elapsed_s": round(duration, 6),
        "candidates_per_kernel_s": round(evaluated / duration),
        "book_p50_ms": round(durations[len(durations) // 2] / 1e6, 4),
        "book_p95_ms": round(durations[int((len(durations) - 1) * 0.95)] / 1e6, 4),
        "selected": dict(selected),
        "rejection_counts": dict(reasons),
        "all_reports_match": True,
        "quantum_inputs_replayed": len(opinions),
        "quantum_caps_checked": dict(caps),
    }


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--file", type=Path, default=Path("data/qunbit-public-screen.json.gz")
    )
    cli.add_argument("--capture", action="store_true")
    cli.add_argument(
        "--seconds", type=int, default=30, choices=range(5, 151), metavar="5..150"
    )
    args = cli.parse_args()
    if args.capture:
        capture(args.file, args.seconds)
    print(json.dumps(replay(args.file), indent=2, ensure_ascii=False))
