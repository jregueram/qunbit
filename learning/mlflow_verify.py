"""Verify the optional MLflow path in a fresh local store with network sockets blocked."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path


def verify(directory):
    attempts = []
    probes = []

    def offline(event, args):
        if event in {"socket.connect", "socket.bind", "socket.sendto"}:
            if event == "socket.bind" and args[1] == ("::1", 0):
                # urllib3 checks IPv6 support at import; it handles bind refusal.
                probes.append(event)
                raise OSError("Prueba local de IPv6 bloqueada")
            attempts.append(event)
            raise RuntimeError("Acceso a red durante el ensayo offline")

    sys.addaudithook(offline)
    from learning.mlflow_local import inspect_run, restore, track
    from learning.online import OnlineModel

    run = track(directory)
    key = run["run_id"]
    if inspect_run(directory, key) != run:
        raise AssertionError("El expediente recuperado difiere del emitido")
    db = OnlineModel(directory / "lab.sqlite3")
    db.rollback(0)
    result = restore(directory, key)["active_model"]
    if (result["weight"], result["bias"], result["restored_from"]) != (
        run["model"]["weight"],
        run["model"]["bias"],
        run["model"]["version"],
    ):
        raise AssertionError("Los pesos restaurados difieren de los registrados")
    file = next((directory / "artifacts").rglob("weights.json"))
    weights = json.loads(file.read_text(encoding="utf-8"))
    weights["bias"] += 1
    file.write_text(json.dumps(weights), encoding="utf-8")
    try:
        restore(directory, key)
    except ValueError as exc:
        if "Huella" not in str(exc):
            raise
    else:
        raise AssertionError("Se aceptó un artefacto con pesos alterados")
    if attempts:
        raise AssertionError(attempts)
    print(
        json.dumps(
            {
                "offline_run": "OK",
                "network_attempts": len(attempts),
                "blocked_ipv6_probes": len(probes),
                "restored_from": result["restored_from"],
                "new_version": result["version"],
                "tampered_artifact_rejected": True,
            }
        )
    )


if __name__ == "__main__":
    if len(sys.argv) == 2:
        verify(Path(sys.argv[1]))
    else:
        # Closing the subprocess releases SQLAlchemy's Windows file handles before cleanup.
        with tempfile.TemporaryDirectory() as temp:
            subprocess.run(
                [sys.executable, "-m", "learning.mlflow_verify", temp], check=True
            )
