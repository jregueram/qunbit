"""Read-only evidence for the owner-facing provider and learning panels."""
from contextlib import closing
from pathlib import Path
import sqlite3

from backend import belenos_decisions
from backend.verdicts import readonly


TECHNOLOGY = {
    "IBM Quantum": "Circuitos superconductores",
    "IQM Resonance": "Circuitos superconductores",
    "Quandela Cloud": "Fotónica",
    "Open Quantum": "Pasarela a varios procesadores",
    "Quafu-SQC": "Circuitos superconductores",
    "D-Wave Ocean": "Optimización binaria local",
    "D-Wave Leap": "Recocido cuántico",
    "Rigetti": "Circuitos superconductores",
    "Pasqal": "Átomos neutros",
    "Quantinuum": "Iones atrapados",
}

# These are catalogue references, never claims of an account or running job.
REFERENCES = {
    "Google Quantum AI": "Circuitos superconductores",
    "Amazon Braket": "Pasarela a varios procesadores",
    "Microsoft Azure Quantum": "Pasarela a varios procesadores",
    "IonQ": "Iones atrapados",
    "QuEra": "Átomos neutros",
    "Oxford Quantum Circuits": "Circuitos superconductores",
    "OVHcloud Quantum Computing": "Plataforma cuántica",
}


def job_counts(directory, provider, now):
    belenos = provider == "Quandela Cloud"
    table = "submissions" if belenos else "provider_submissions"
    query = "started<=?" if belenos else "started<=? AND provider=?"
    args = (now,) if belenos else (now, provider)
    try:
        with closing(readonly(Path(directory) / "belenos-live.sqlite3")) as db:
            return dict(db.execute(f"SELECT state, COUNT(*) FROM {table} WHERE {query} GROUP BY state", args))
    except (OSError, sqlite3.Error):
        return None


def enrich(payload, directory):
    now = payload["as_of"]
    for row in payload["inventory"]:
        name = row["provider"]
        row["technology"] = TECHNOLOGY.get(name)
        if name in ("Quandela Cloud", "IQM Resonance", "Open Quantum", "Quafu-SQC"):
            row["jobs_by_state"] = job_counts(directory, name, now)
            row["history"] = belenos_decisions.summary(directory, now, None if name == "Quandela Cloud" else name)
    present = {row["provider"] for row in payload["inventory"]}
    payload["inventory"].extend(dict(provider=name, technology=tech, adapter="reference_only",
        direct_hardware_adapter=False) for name, tech in REFERENCES.items() if name not in present)
    if payload.get("opportunity") is None:
        from engines.quantum.team_evidence import local_reference
        payload["reference_circuit"] = local_reference()
    from learning.physical_histograms import status
    try:
        payload["physical_learning"] = status(directory)
    except (OSError, sqlite3.Error, ValueError):
        payload["physical_learning"] = {"status": "No se pudo leer el diario de aprendizaje físico."}
    from engines.quantum.expansion_worker import status as federation_status
    try:
        payload["federation"]=federation_status(directory)
    except (OSError,sqlite3.Error,ValueError,ImportError):
        payload["federation"]={"routes":[],"error":"Registro de ampliación no disponible"}
    return payload
