"""Quantum evidence for the local assistant. All operations are read-only."""

import math
import sqlite3
from functools import lru_cache

from engines.quantum import orchestration, tournament
from learning import physical_histograms


@lru_cache(maxsize=1)
def _reference_tournament():
    # All inputs of this illustrative benchmark are constants in tournament.py.
    return tournament.tournament()


def local_reference():
    """Report the repository's four-asset example independently of market data."""
    result = _reference_tournament()
    estimate = result["qaoa"]
    receipt = {
        "source": result["source"],
        "backend": "HP CPU statevector",
        "status": estimate["status"],
        "market_input": False,
        "physical_job": False,
    }
    if "mask" in estimate:
        receipt.update(
            qubits=estimate["qubits"],
            layers=estimate["depth"],
            classical_mask=result["classic"]["mask"],
            simulated_mask=estimate["mask"],
            energy_gap=estimate["gap"],
        )
    return receipt


def model_evidence(directory):
    """Expose the trained model and its prospective control, even between offers."""
    report = physical_histograms.status(directory)
    result = {
        "model": physical_histograms.MODEL,
        "method": "Classical SGD using measured QPU histogram features",
        "scope": "forecast research only",
        "status": report["status"],
        "trained_samples": report["trained_samples"],
        "promoted": report["promoted"],
    }
    for key in ("model_version", "last_training_at", "receipts", "prospective"):
        if report.get(key) is not None:
            result[key] = report[key]
    guard = report.get("protected_gate")
    if guard:
        result["protected_gate"] = {key: guard[key] for key in ("selected", "days", "required_days")}
    return result


def market_receipt(directory, now):
    """Expose only a settled physical market batch already observed at consultation time."""
    from engines.quantum.market_pool import MAX_MARKETS, SHOTS, market_pool_status

    receipt = {"status": "no_verified_physical_receipt", "execution_authority": False}
    board = market_pool_status(directory, now)
    latest = board.get("latest") or {}
    if latest.get("state") != "completed" or board.get("state") == "read_unavailable":
        return receipt

    backend = latest.get("backend")
    job_id = latest.get("job_id")
    received = latest.get("received_at")
    submitted = latest.get("submitted_at")
    rows = latest.get("comparisons")
    if (not isinstance(backend, str) or not backend.startswith("ibm_")
            or any(name in backend.lower() for name in ("simulator", "fake", "aer_"))
            or not isinstance(job_id, str) or not job_id
            or type(received) not in (int, float) or type(submitted) not in (int, float)
            or not 0 < submitted <= received <= now
            or not isinstance(rows, list) or not 0 < len(rows) <= MAX_MARKETS):
        return receipt

    markets = []
    for row in rows:
        if not isinstance(row, dict):
            return receipt
        counts = row.get("counts")
        if (not isinstance(counts, dict) or not counts
                or any(k not in ("00", "01", "10", "11") or type(n) is not int or n < 0
                       for k, n in counts.items()) or sum(counts.values()) != SHOTS):
            return receipt
        metrics = ("exact_min_energy", "physical_expected_regret", "simulated_expected_regret")
        if any(type(row.get(k)) not in (float, int) or not math.isfinite(row[k]) for k in metrics):
            return receipt
        best = row.get("classical_optima")
        mode = row.get("physical_mode")
        if (not isinstance(row.get("market"), str) or not isinstance(row.get("input_hash"), str)
                or not isinstance(best, list) or not best
                or any(type(v) is not int or v not in range(4) for v in best)
                or (mode is not None and (type(mode) is not int or mode not in range(4)))):
            return receipt
        item = {k: row[k] for k in ("market", "input_hash", "classical_optima", "physical_mode", *metrics)}
        markets.append(item)

    return {
        "status": "physical_receipt", "scope": "shadow_market_research",
        "execution_authority": False, "provider": "IBM Open", "backend": backend,
        "job_id": job_id, "submitted_at": submitted, "received_at": received,
        "age_seconds": now - received, "shots": len(markets) * SHOTS,
        "objective_units": "dimensionless", "markets": markets,
    }


def for_team(directory, now):
    context = {
        "as_of": now,
        "execution_authority": False,
        "scope": "local_and_persisted_receipts",
    }
    context["market_research"] = market_receipt(directory, now)
    try:
        context["physical_learning"] = model_evidence(directory)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        context["physical_learning"] = {"status": "unavailable"}
    try:
        row = orchestration.current_opportunity(directory, now)
        if row is not None:
            evidence = orchestration.compare(directory, row, None, now)
            context["status"] = "available"
            context["data"] = evidence
            return context
        context["status"] = "no_current_opportunity"
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError):
        context["status"] = "unverifiable_input"
    context["reference_circuit"] = local_reference()
    return context
