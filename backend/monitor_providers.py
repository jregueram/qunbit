"""Local provider receipts used only by the Windows monitor display process."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3

from backend.quantum_observer import summary

PROVIDERS = ("IBM Quantum", "IQM Resonance", "Open Quantum", "Quandela Cloud", "Quafu-SQC")


def epoch(value):
    if isinstance(value, (float, int)):
        return value
    try:
        return datetime.fromisoformat(value).timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def receipts(directory, now):
    pool = directory / "qpu-multiproveedor"
    latest = {}

    def remember(provider, backend, job, at, origin):
        when = epoch(at)
        if when is not None and when <= now and job and backend and when >= latest.get((provider, backend), {}).get("at", 0):
            latest[provider, backend] = dict(provider=provider, backend=backend, job=job, at=when, origin=origin)

    sources = [
        ("qpu-evidence.sqlite3", """SELECT 'IBM Quantum',backend,job_id,completed FROM jobs WHERE status='completed'
            AND counts IS NOT NULL AND counts NOT IN ('{}','null') AND completed<=?""", "motor"),
        ("belenos-live.sqlite3", "SELECT 'Quandela Cloud',backend,job_id,received FROM results WHERE counts NOT IN ('{}','null') AND received<=?", "motor"),
        ("belenos-live.sqlite3", "SELECT provider,backend,job_id,received FROM provider_results WHERE counts NOT IN ('{}','null') AND received<=?", "motor"),
        ("qpu-multiproveedor/evidence.sqlite3", """SELECT provider,backend,job_id,received FROM work
          WHERE state NOT IN ('failed','closed') AND counts NOT IN ('{}','null') AND received<=?""", "observador"),
    ]
    for file, query, origin in sources:
        try:
            with closing(sqlite3.connect((directory/file).resolve().as_uri()+"?mode=ro", uri=True, timeout=.1)) as db:
                # One latest dated receipt per backend, including historical processors.
                sql = "WITH src(p,b,j,t) AS ("+query+") SELECT p,b,j,t FROM (SELECT *, row_number() OVER (PARTITION BY p,b ORDER BY t DESC,j DESC) AS rn FROM src) WHERE rn=1"
                for row in db.execute(sql, (now,)):
                    remember(*row, origin)
        except (OSError, sqlite3.Error):
            continue
    for file in pool.glob("verificacion-hardware-*.json"):
        try:
            if file.stat().st_size > 65536:
                continue
            doc = json.loads(file.read_bytes())
            for row in doc["results"]:
                counts = row.get("counts")
                if isinstance(counts, dict) and counts and all(type(n) is int and n >= 0 for n in counts.values()) and sum(counts.values()) == row.get("shots") and row["shots"] > 0:
                    remember(row["provider"], row["backend"], row["job_id"], doc["verified_at"], "prueba física")
                    key = (row["provider"], row["backend"])
                    if key in latest and isinstance(row.get("device"), str):
                        latest[key]["device"] = row["device"]
        except (ValueError, OSError, TypeError, KeyError):
            continue
    return list(latest.values())


def read(directory, now):
    directory = Path(directory)
    observer = summary(directory)
    return dict(observed=epoch(observer.get("updated_at")), providers=observer["providers"],
                receipts=receipts(directory, now))
