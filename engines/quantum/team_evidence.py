"""Quantum evidence for the local assistant. All operations are read-only."""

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


def for_team(directory, now):
    context = {
        "as_of": now,
        "execution_authority": False,
        "scope": "local_and_persisted_receipts",
    }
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
