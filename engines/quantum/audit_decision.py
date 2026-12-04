"""Reproduce the quality of a recorded QPU job from public market inputs, offline."""

import argparse
import itertools
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from statistics import fmean

from engines.quantum.decision_quality import TARGETS_BY_DIMENSION, evaluate_readout
from agents.quantum_allocation import AUTONOMOUS_TARGETS
from engines.quantum.physical import bar_hash, digest
from engines.quantum.tournament import probabilities
from paper_trading.v2_bars import windows
from paper_trading.v2_market import OHLC_SOURCE, Book, D, stamp
from paper_trading.v2_opportunities import scan
from paper_trading.v2_stream import PUBLIC_SOURCES

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "docs/QPU_DECISION_AUDIT.json"
RECEIPT = ROOT / "docs/QPU_HARDWARE_RUN.json"


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def capture(directory, receipt):
    """Read only the specified completed job, public quotes and decision aggregates."""
    pid = receipt["job_id"]
    with closing(readonly(directory / "qpu-evidence.sqlite3")) as db:
        db.row_factory = sqlite3.Row
        job = db.execute(
            "SELECT input_hash,created,expires,specs,counts,backend FROM jobs WHERE job_id=? AND status='completed'",
            (pid,),
        ).fetchone()
    if job is None or not (
        receipt["simulator"] is False
        and receipt["provider_status"] == "DONE"
        and job["backend"] == receipt["backend"]
        and job["input_hash"] == receipt["input_sha256"]
        and json.loads(job["counts"]) == receipt["counts"]
    ):
        raise ValueError("El recibo y la evidencia física local deben coincidir")
    specs = json.loads(job["specs"])
    with closing(readonly(directory / "paper_v2.sqlite3")) as db:
        bars = windows(db, OHLC_SOURCE, job["created"])
        start = datetime.fromisoformat(receipt["received_utc"]).timestamp()
        db.row_factory = sqlite3.Row
        observed = db.execute(
            """SELECT c.id,c.at,c.source,c.books,u.signals,u.news,c.decisions,s.report FROM advice_used u
               JOIN quantum_reports q ON q.signal_cycle=u.quantum_cycle JOIN cycles c ON c.id=u.cycle
               JOIN scans s ON s.cycle=c.id WHERE c.at>=? AND c.at<? AND
               json_extract(q.payload,'$.hardware.job_id')=? AND json_extract(q.payload,'$.hardware.applicable')=1
               AND s.report!='{}' ORDER BY c.id""",
            (start, job["expires"], pid),
        )
        first = None
        cycles = 0
        totals = {
            a: {"screens": 0, "feasible": 0, "selected": 0, "fills": 0} for a in specs
        }
        for row in observed:
            if row["source"] not in PUBLIC_SOURCES:
                raise ValueError("Procedencia del libro desconocida")
            cycles += 1
            if first is None:
                first = {
                    "cycle": row["id"],
                    "at": row["at"],
                    "source": row["source"],
                    "books": {
                        a: b for a, b in json.loads(row["books"]).items() if a in specs
                    },
                    "signals": {
                        a: s
                        for a, s in json.loads(row["signals"]).items()
                        if a in specs
                    },
                    "news_fresh": bool(json.loads(row["news"]).get("fresh")),
                }
            decisions = json.loads(row["decisions"])
            for a, r in json.loads(row["report"]).items():
                if a in totals:
                    totals[a]["screens"] += 1
                    totals[a]["feasible"] += r["unique_feasible"]
                    totals[a]["selected"] += int(bool(r["selected"]))
                    totals[a]["fills"] += int(decisions.get(a) == "filled")
    return {
        "job_id": pid,
        "provider": receipt["provider"],
        "backend": job["backend"],
        "shots": receipt["shots_per_asset"],
        "created_utc": stamp(job["created"]),
        "expires_utc": stamp(job["expires"]),
        "received_utc": receipt["received_utc"],
        "input_sha256": job["input_hash"],
        "bar_source": OHLC_SOURCE,
        "specifications": specs,
        "bars": {a: bars[a] for a in specs},
        "counts": receipt["counts"],
        "first_screen": first,
        "archive_observed": {"cycles_with_screen": cycles, "by_asset": totals},
    }


def objective(returns, targets):
    strength = fmean(returns) / max(math.sqrt(fmean(x * x for x in returns)), 0.0001)
    return strength, [0.5 * (t / targets[-1]) ** 2 - strength * t / targets[-1] for t in targets]


def standardized_screen(data, asset, target):
    frame = data["first_screen"]
    if not frame:
        return None
    b = frame["books"][asset]
    book = Book(
        *(D(b[k]) for k in ("bid", "ask", "bid_size", "ask_size")),
        b["bid_at"],
        b["ask_at"],
        b.get("received_at"),
    )
    params = {
        "now": frame["at"],
        "signal": frame["signals"].get(asset, "hold"),
        "cash_chf": 10_000,
        "equity_chf": 10_000,
        "held_units": 0,
        "can_buy": frame["news_fresh"],
    }
    history = [bar[1] for bar in data["bars"][asset]]
    out = {}
    for label, kwargs in [
        ("without_hardware_limit", {}),
        (
            "with_validated_target",
            {"physical_target_pct": target if target is not None else -1},
        ),
    ]:
        r = scan(asset, history, book, **params, **kwargs)
        chosen = r["selected"]
        out[label] = {
            "unique_feasible": r["unique_feasible"],
            "selected": None
            if not chosen
            else {
                "side": chosen["side"],
                "target_pct": chosen["target_pct"],
                "estimated_edge_pct": chosen["edge_pct"],
                "model_roundtrip_cost_pct": chosen["roundtrip_cost_pct"],
                "estimated_margin_after_cost_bps": 100
                * (chosen["edge_pct"] - chosen["roundtrip_cost_pct"]),
            },
        }
    return out


def analyze(data):
    specs = data["specifications"]
    if digest(specs) != data["input_sha256"]:
        raise ValueError("La huella del circuito no coincide con el trabajo")
    results = {}
    for asset, s in specs.items():
        dim = len(s["energies"])
        targets = TARGETS_BY_DIMENSION[dim]
        version = s.get("model_version")
        if version == 3:
            if dim != 8 or tuple(s.get("targets_pct", ())) != AUTONOMOUS_TARGETS:
                raise ValueError("Invalid v3 exposure targets")
            targets = AUTONOMOUS_TARGETS
        bars = data["bars"][asset]
        # Older and versioned inputs store the same causal market snapshot but
        # may domain-separate the hash by model version.
        versions = {
            digest([1, asset, data["bar_source"], bars]),
            digest([2, asset, data["bar_source"], bars]),
        }
        if version in (2, 3):
            current_hash = bar_hash(asset, data["bar_source"], bars, autonomous=version == 3)
            versions = {current_hash} if version == 3 else versions | {current_hash}
        if s["hash"] not in versions:
            raise ValueError(f"Las velas no coinciden con la huella de {asset}")
        at = datetime.fromisoformat(data["created_utc"]).timestamp()
        if any(
            end > known or known > at or close <= 0 for end, close, known in bars
        ) or any(b[0] - a[0] != 300 for a, b in itertools.pairwise(bars)):
            raise ValueError("Ventana de velas sin causalidad demostrable")
        returns = [b[1] / a[1] - 1 for a, b in itertools.pairwise(bars)]
        strength, energies = objective(returns, targets)
        if any(
            abs(x - y) > 1e-12 for x, y in zip(energies, s["energies"], strict=True)
        ):
            raise ValueError("Objetivo diferente al enviado")
        ideal = probabilities(energies, dim.bit_length() - 1, s["gamma"], s["beta"])
        if (
            max(abs(x - y) for x, y in zip(ideal, s["probabilities"], strict=True))
            > 1e-12
        ):
            raise ValueError("La distribución ideal no reproduce el circuito sellado")
        counts = data["counts"][asset]
        quality = evaluate_readout(
            energies,
            ideal,
            counts,
            data["shots"],
            batch_assets=len(specs),
            targets=targets, model_version=version,
        )
        if quality["reason"] == "invalid_readout":
            raise ValueError("Histograma inválido")
        exact_index = targets.index(quality["exact_target_pct"])
        boundaries = [(a + b) / (2 * targets[-1]) for a, b in itertools.pairwise(targets)]
        jackknife = {}
        for i in range(len(returns)):
            _, e = objective(returns[:i] + returns[i + 1 :], targets)
            winner = str(targets[min(range(dim), key=e.__getitem__)])
            jackknife[winner] = jackknife.get(winner, 0) + 1
        results[asset] = {
            "quality": quality,
            "observed_counts": counts,
            "strength_drift_over_rms": strength,
            "strength_distance_to_nearest_change_of_optimal_target": min(
                abs(strength - x) for x in boundaries
            ),
            "leave_one_return_out_classical_targets": jackknife,
            "frequency_of_classical_optimum_in_physical_shots": counts.get(
                format(exact_index, f"0{dim.bit_length() - 1}b"), 0
            )
            / data["shots"],
            "standardized_screen": standardized_screen(
                data, asset, quality["target_pct"]
            ),
        }
    return {
        "schema": 1,
        "inputs_sha256": digest(data),
        "inputs": data,
        "results": results,
        "scope": "Medidas físicas de un trabajo, objetivo de exposición normalizado y cuatro ventanas observadas; no son frecuencias de rentabilidad. El contrafactual del primer libro usa 10.000 CHF y ninguna posición. La retirada de un retorno comprueba sensibilidad del objetivo y no es un intervalo predictivo.",
        "accepted": sum(r["quality"]["accepted"] for r in results.values()),
        "assets_evaluated": len(results),
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--capture-local",
        type=Path,
        help="Leer exclusivamente evidencia existente, sin llamar al proveedor",
    )
    cli.add_argument("--receipt", type=Path, default=RECEIPT)
    cli.add_argument("--file", type=Path, default=REPORT)
    args = cli.parse_args()
    if args.capture_local:
        data = capture(
            args.capture_local, json.loads(args.receipt.read_text(encoding="utf-8"))
        )
        out = analyze(data)
        args.file.write_text(
            json.dumps(out, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
    else:
        out = json.loads(args.file.read_text(encoding="utf-8"))
        if out != analyze(out["inputs"]):
            raise ValueError("La reproducción difiere del informe")
    print(
        "Trabajo",
        out["inputs"]["job_id"],
        "· dictámenes resueltos",
        out["accepted"],
        "/",
        out["assets_evaluated"],
    )


if __name__ == "__main__":
    main()
