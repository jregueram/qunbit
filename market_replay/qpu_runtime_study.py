"""Compara recibos físicos ya archivados con el mínimo de sus mismas energías."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
from statistics import median
from time import perf_counter_ns

from backend.verdicts import readonly
from engines.quantum import strategic
from engines.quantum.decision_quality import evaluate_readout
from engines.quantum.ibm_provider import SHOTS
from engines.quantum.physical import BAR_SECONDS, digest


def epoch(text):
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError("un reloj carece de zona horaria")
    return dt.timestamp()


def utc(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def finite(value):
    return type(value) in (float, int) and math.isfinite(value)


def exact(energies):
    return min(range(len(energies)), key=energies.__getitem__)


def verify(db, row):
    specs = json.loads(row["specs"])
    counts = json.loads(row["counts"])
    if not isinstance(specs, dict) or not specs or not isinstance(counts, dict) or specs.keys() != counts.keys():
        raise ValueError("lote incompleto")
    created, received, deadline = row["created"], row["completed"], row["expires"]
    if not all(map(finite, (created, received, deadline))) or created > received:
        raise ValueError("relojes del HP incoherentes")
    strategic_batch = strategic.SYMBOL in specs
    backend = row["backend"]
    if not isinstance(backend, str) or not backend.startswith("ibm_") or "simulator" in backend or "fake" in backend:
        raise ValueError("identidad física ausente")
    end = epoch(row["provider_finished"]) if row.get("provider_finished") is not None else None
    if end is not None and not created <= end <= received:
        raise ValueError("reloj del proveedor incoherente")
    if strategic_batch:
        proposal = db.execute("SELECT * FROM strategic_proposals WHERE input_hash=?", (row["input_hash"],)).fetchone()
        if not proposal or set(specs) != {strategic.SYMBOL}:
            raise ValueError("propuesta semanal ausente o mezclada")
        inputs = json.loads(proposal["inputs"])
        if (
            json.loads(proposal["specs"]) != specs
            or strategic.fingerprint(inputs, specs) != row["input_hash"]
            or inputs["week_end"] != proposal["week_end"]
            or not proposal["week_end"] <= proposal["known_at"] <= proposal["recorded_at"] <= created
            or deadline != proposal["expires"] or deadline != proposal["week_end"] + strategic.WEEK
            or end is None
        ):
            raise ValueError("propuesta semanal sin verificar")
    elif digest(specs) != row["input_hash"]:
        raise ValueError("huella intradía incorrecta")
    records, energies_by_circuit, expiries = [], [], []
    for instrument, spec in sorted(specs.items()):
        energies = spec["energies"]
        quality = evaluate_readout(
            energies, spec["probabilities"], counts[instrument], SHOTS, batch_assets=len(specs),
            targets=None if strategic_batch else spec.get("targets_pct"), state_indices=strategic_batch,
        )
        if quality["reason"] == "invalid_readout":
            raise ValueError("histograma o especificación inválidos")
        optimum = exact(energies)
        bits = quality["qubits"]
        hist = counts[instrument]
        measured = [hist.get(format(i, f"0{bits}b"), 0) for i in range(len(energies))]
        mode = measured.index(max(measured))
        if strategic_batch:
            expiry = deadline
        else:
            close = epoch(spec["last_close_utc"])
            if close > created:
                raise ValueError("propuesta anterior al cierre")
            expiry = close + BAR_SECONDS + 30
        expiries.append(expiry)
        records.append({
            "bits": bits, "modal_equals_exact": mode == optimum,
            "modal_tie": measured.count(max(measured)) > 1, "energy_tie": energies.count(energies[optimum]) > 1,
            "quality": quality["reason"], "accepted": quality["accepted"],
            "accepted_on_time": quality["accepted"] and received < expiry and row["status"] == "completed",
        })
        energies_by_circuit.append(energies)
    if deadline != min(expiries):
        raise ValueError("vencimiento del lote incoherente")
    return ("weekly" if strategic_batch else "intraday"), end, records, energies_by_circuit


def totals(circuits):
    return {
        "circuits": len(circuits), "shots": SHOTS * len(circuits),
        "raw_agree": sum(c["modal_equals_exact"] for c in circuits),
        "raw_mode_ties": sum(c["modal_tie"] for c in circuits),
        "exact_ties": sum(c["energy_tie"] for c in circuits),
        "accepted": sum(c["accepted"] for c in circuits),
        "accepted_agree": sum(c["accepted"] and c["modal_equals_exact"] for c in circuits),
        "accepted_on_time": sum(c["accepted_on_time"] for c in circuits),
        "reasons": dict(sorted(Counter(c["quality"] for c in circuits).items())),
        "by_qubits": dict(sorted(Counter(c["bits"] for c in circuits).items())),
    }


def audit(db, cutoff, repeats=1000):
    if not finite(cutoff) or type(repeats) is not int or repeats < 1:
        raise ValueError("Se requiere corte finito y repeticiones positivas.")
    rows = [dict(r) for r in db.execute(
        "SELECT * FROM jobs WHERE completed IS NOT NULL AND completed<=? ORDER BY completed,input_hash", (cutoff,)
    )]
    ids = Counter(r["job_id"] for r in rows if r["job_id"])
    jobs, groups, energy_vectors = [], {"weekly": [], "intraday": []}, []
    usage, missing_usage, excluded = {}, set(), Counter()
    fingerprint = hashlib.sha256()
    for row in rows:
        fingerprint.update(json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())
        job = row["job_id"]
        if row["status"] not in ("completed", "expired") or not job:
            excluded["sin recibo físico completado"] += 1
            continue
        seconds = row.get("used_seconds")
        if ids[job] != 1:
            excluded["identidad de trabajo duplicada"] += 1
            missing_usage.add(job)
            continue
        if finite(seconds) and seconds >= 0:
            usage[job] = seconds
        else:
            missing_usage.add(job)
        try:
            branch, end, circuits, vectors = verify(db, row)
        except (ValueError, KeyError, TypeError, OverflowError) as err:
            reason = str(err) if type(err) is ValueError and not isinstance(err, json.JSONDecodeError) else "estructura de recibo inválida"
            excluded[reason] += 1
            continue
        groups[branch].extend(circuits)
        energy_vectors.extend(vectors)
        jobs.append({
            "cohort": branch, "backend": row["backend"], "input_hash": row["input_hash"],
            "created_utc": utc(row["created"]), "received_utc": utc(row["completed"]),
            "hp_elapsed_s": row["completed"] - row["created"],
            "finish_to_receipt_s": None if end is None else row["completed"] - end,
            "qpu_s": usage.get(job), **totals(circuits),
        })
    timings = []
    if energy_vectors:
        for _ in range(7):
            start = perf_counter_ns()
            for _ in range(repeats):
                for energies in energy_vectors:
                    exact(energies)
            timings.append((perf_counter_ns() - start) / (repeats * len(energy_vectors)))
    elapsed = [j["hp_elapsed_s"] for j in jobs]
    return {
        "cutoff_utc": utc(cutoff), "archived_rows": len(rows), "archived_rows_sha256": fingerprint.hexdigest(),
        "pending_at_cutoff": db.execute("SELECT count(*) FROM jobs WHERE created<=? AND (completed IS NULL OR completed>?)", (cutoff, cutoff)).fetchone()[0],
        "excluded_rows": dict(excluded), "verified_jobs": len(jobs),
        "measured_qpu_s": sum(usage.values()), "jobs_with_known_usage": len(usage), "jobs_without_known_usage": len(missing_usage),
        "jobs_without_provider_end": sum(j["finish_to_receipt_s"] is None for j in jobs),
        "hp_elapsed_median_s": median(elapsed) if elapsed else None,
        "hp_elapsed_range_s": [min(elapsed), max(elapsed)] if elapsed else [],
        "cpu_argmin_median_ns_per_circuit": median(timings) if timings else None,
        "cpu_argmin_repetitions_per_pass": repeats, "cpu_argmin_passes": len(timings),
        "cohorts": {name: totals(rows) for name, rows in groups.items()},
        "total": totals(groups["intraday"] + groups["weekly"]), "jobs": jobs,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/qunbit-v02/qpu-evidence.sqlite3"))
    parser.add_argument("--as-of", default="2026-12-03T16:12:00+00:00")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with closing(readonly(args.db)) as db:
        result = audit(db, epoch(args.as_of))
    payload = json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(payload, encoding="utf-8")
    else:
        print(payload, end="")


if __name__ == "__main__":
    main()
