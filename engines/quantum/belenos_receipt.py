"""Read and preserve the first physical Belenos experiment, independently of live orders."""

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path
from uuid import UUID

from engines.quantum.quandela_photonic import decode_photonic_counts

ROOT = Path(__file__).resolve().parents[2]
JOB_FILE = "belenos-premier-job.json"


def decode_response(encoded, modes=8):
    from perceval.serialization import deserialize
    from perceval.utils import BSCount, BSSamples

    measurement = deserialize(json.loads(encoded), strict=False)["results"]
    if isinstance(measurement, BSSamples):
        measurement = Counter(measurement)
    elif not isinstance(measurement, (BSCount, dict)):
        raise ValueError("Se esperaba un histograma de detecciones físicas.")
    return decode_photonic_counts(measurement, modes, physical_modes=modes)


def decode_in_sdk(encoded):
    sdk = ROOT / ".tools/qpu-quandela/Scripts/python.exe"
    process = subprocess.run(
        [str(sdk), "-m", "engines.quantum.belenos_receipt"],
        cwd=ROOT, input=encoded, capture_output=True, encoding="utf-8", timeout=45,
        check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(process.stdout)


def get_job(part, job_id):
    import requests
    from engines.quantum.quandela_cloud import HOST

    with requests.Session() as session:
        session.trust_env = False
        response = session.get(
            f"{HOST}/api/job/{part}/{job_id}", allow_redirects=False, timeout=(3, 10),
            headers={"Authorization": "Bearer " + os.environ["QUNBIT_QUANDELA_TOKEN"]},
        )
        if response.status_code != 200:
            raise OSError("Quandela no devolvió el trabajo.")
        return response.json()


def observe(private, row, now, fetch=get_job, decode=decode_in_sdk):
    from paper_trading.v2_market import stamp

    path = private / JOB_FILE
    if not path.exists():
        return row
    job = json.loads(path.read_text(encoding="utf-8"))
    if not job.get("job_id"):
        return dict(row, state="Envío pendiente de conciliación")
    job_id = str(UUID(job["job_id"]))
    if job.get("backend") != "qpu:belenos":
        raise ValueError("El trabajo no pertenece a Belenos.")
    archive = private / f"belenos-receipt-{job_id}.json"
    base = dict(row, backend=job["backend"], job_id=job_id)
    if archive.exists():
        receipt = json.loads(archive.read_text(encoding="utf-8"))
    else:
        status = fetch("status", job_id)
        state = status["status"]
        if state != "completed":
            if state in ("waiting", "running", "suspended"):
                label, message = {
                    "waiting": ("En cola de hardware", "Belenos ha aceptado el circuito."),
                    "running": ("En ejecución física", "Belenos está midiendo el circuito."),
                    "suspended": ("Suspendido por el proveedor", "Quandela ha suspendido el trabajo."),
                }[state]
                if state == "waiting" and row.get("platform_status") == "calibration":
                    message += " El procesador está en calibración."
                return dict(base, state=label, reason=message)
            return dict(base, state="Trabajo sin medición", reason=f"Estado en Belenos: {state}.")
        result = fetch("result", job_id)
        if str(result["job_id"]) != job_id:
            raise ValueError("Quandela devolvió otro trabajo.")
        if not result.get("results"):
            return dict(base, state="Esperando publicación del resultado")
        decoded = decode(result["results"])
        receipt = dict(
            backend=job["backend"], job_id=job_id, received_at=stamp(now),
            mode="shadow", duration_seconds=result.get("duration"),
            provider_shots=result.get("shots"), measurement=decoded,
        )
        temp = archive.with_suffix(".tmp")
        temp.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, archive)
    if receipt["job_id"] != job_id or receipt["backend"] != job["backend"]:
        raise ValueError("El recibo no corresponde a este trabajo.")
    measurement = receipt["measurement"]
    counts = measurement["counts"]
    shots = measurement["detected"]
    if not shots:
        return dict(base, state="Medición física inconclusa", reason="Sin detecciones de un solo fotón.")
    leaders = sorted(k for k, v in counts.items() if v == max(counts.values()))
    reason = (
        f"{shots} detecciones válidas en ocho alternativas. "
        f"Mayor frecuencia: {', '.join(leaders)} ({max(counts.values())}/{shots}). "
        "Evaluación histórica en sombra."
    )
    return dict(base, shots=shots, state="Medición física recibida", reason=reason)


if __name__ == "__main__":
    print(json.dumps(decode_response(sys.stdin.read())))
