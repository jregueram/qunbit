"""HP lifecycle and account-visible diagnostics for the independent quantum observer."""

import json
import logging
import os
import subprocess
import sys
from scripts.specialized_maintenance import detached_env
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AUTHORITY = ROOT / "data" / "qunbit-v02"
STATUS = "quantum-free-pool-status.json"


def start(directory, authority=AUTHORITY):
    directory = Path(directory).resolve()
    if directory != authority.resolve():
        return None
    interpreter = ROOT / ".tools" / "qpu-proveedores" / "Scripts" / "python.exe"
    try:
        return subprocess.Popen(
            [
                str(interpreter) if interpreter.is_file() else sys.executable,
                "-m",
                "engines.quantum.free_pool",
                "--data",
                str(directory),
                "--watch",
            ],
            cwd=ROOT,
            env=detached_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except OSError as error:
        logging.getLogger(__name__).warning(
            "No se pudo iniciar el observador cuántico (%s)", type(error).__name__
        )
        return None


def stop(child):
    # A duplicate exits by itself. Only stop a process handle created by this server.
    if child is None or child.poll() is not None:
        return
    try:
        child.terminate()
        child.wait(timeout=3)
    except OSError, subprocess.TimeoutExpired:
        logging.getLogger(__name__).warning(
            "El observador cuántico no confirmó su cierre"
        )


def label(value, size):
    if isinstance(value, str) and 0 < len(value) <= size and value.isprintable():
        return value
    return None


def summary(directory):
    empty = {"mode": "shadow", "updated_at": None, "providers": []}
    try:
        with (Path(directory) / STATUS).open("rb") as source:
            data = source.read(32_769)
        if len(data) > 32_768:
            return empty
        report = json.loads(data)
        if (
            not isinstance(report, dict)
            or report.get("mode") != "shadow"
            or not isinstance(report.get("providers"), list)
            or len(report["providers"]) > 32
        ):
            return empty
        at = datetime.fromisoformat(report["updated_at"])
        if at.tzinfo is None:
            return empty
        providers = []
        for item in report["providers"]:
            if not isinstance(item, dict):
                continue
            provider, state = (
                label(item.get("provider"), 80),
                label(item.get("state"), 120),
            )
            if not provider or not state:
                continue
            shots = item.get("shots")
            providers.append(
                {
                    "provider": provider,
                    "state": state,
                    "ready": item.get("ready") is True,
                    "reason": label(item.get("reason"), 400),
                    "job_id": label(item.get("job_id"), 240),
                    "backend": label(item.get("backend"), 240),
                    "shots": shots
                    if type(shots) is int and 0 < shots <= 1_000_000_000
                    else 0,
                    "agreement": item["agreement"]
                    if type(item.get("agreement")) is bool
                    else None,
                }
            )
            if provider in ("Quandela Cloud", "IQM Resonance", "Open Quantum", "Quafu-SQC") and item.get("mode") == "paper":
                providers[-1].update(
                    mode="paper", instrument=label(item.get("instrument"), 120),
                    side=item.get("side") if item.get("side") in ("buy", "sell") else None,
                    valid_until=label(item.get("valid_until"), 64),
                )
        mode = "mixed" if any(p.get("mode") == "paper" for p in providers) else "shadow"
        return {"mode": mode, "updated_at": at.isoformat(), "providers": providers}
    except OSError, TypeError, ValueError, KeyError, OverflowError:
        return empty
