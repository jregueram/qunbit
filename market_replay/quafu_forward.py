"""Passive weekly Quafu-SQC observations, with a separate 1,024-shot journal."""

import hashlib
import json
import math
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from engines.quantum.free_pool import readonly, weekly_proposal
from engines.quantum.quafu_sqc import (
    CHIPS,
    PROVIDER,
    SHOTS,
    QuafuSQC,
    raw_counts,
    three_readouts,
    valid_job,
)
from engines.quantum.readout_order import invariant_agreement
from paper_trading.v2_market import stamp

DATABASE = "quafu-sqc.sqlite3"
DAY = 86400
SCHEMA = """CREATE TABLE IF NOT EXISTS work(
    input_hash TEXT PRIMARY KEY, created REAL NOT NULL, expires REAL NOT NULL,
    state TEXT NOT NULL, job_id TEXT UNIQUE, backend TEXT, circuit_sha256 TEXT,
    received REAL, counts TEXT, transpiled TEXT, transpiled_sha256 TEXT, chip_echoed INTEGER, circuit_echo_sha256 TEXT,
    attempted REAL NOT NULL, energies TEXT NOT NULL, agreement INTEGER)"""
LABELS = {
    "reserved": "Envío pendiente de conciliación",
    "unknown": "Envío pendiente de conciliación",
    "refused": "Preparación rechazada",
    "pending": "En cola de hardware",
    "received": "Medición recibida",
    "late": "Medición tardía",
    "invalid": "Recibo inválido",
    "failed": "Trabajo fallido",
    "closed": "Envío conciliado sin medición",
}


def _weekly(directory, now):
    source = directory / "qpu-evidence.sqlite3"
    if not source.is_file():
        return None
    with closing(readonly(source)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='strategic_proposals'"
        ).fetchone():
            return None
        row = db.execute(
            """SELECT * FROM strategic_proposals WHERE recorded_at<=? AND expires>?
                            ORDER BY week_end DESC LIMIT 1""",
            (now, now),
        ).fetchone()
        return weekly_proposal(row) if row else None


def _latest(db):
    return db.execute("SELECT * FROM work ORDER BY created DESC LIMIT 1").fetchone()


def _status(row=None, *, ready=False, reason=""):
    status = {
        "provider": PROVIDER,
        "ready": ready,
        "state": "Esperando propuesta semanal" if ready else "Sin configurar",
        "reason": reason,
        "job_id": None,
        "backend": None,
        "shots": 0,
        "agreement": None,
    }
    if row:
        status.update(
            state=LABELS[row["state"]],
            input_hash=row["input_hash"],
            job_id=row["job_id"],
            backend=row["backend"],
            shots=SHOTS if row["counts"] is not None else 0,
            agreement=bool(row["agreement"]) if row["agreement"] is not None else None,
            received_at=stamp(row["received"]) if row["received"] is not None else None,
            valid_until=stamp(row["expires"]),
            instrument="Cartera semanal",
        )
    return status


def _poll(db, row, provider, clock):
    try:
        answer = provider.poll(row["job_id"], row["backend"])
    except Exception:  # noqa: BLE001 - Preserve the job ID after any unconfirmed polling failure.
        return _status(
            row, reason="La consulta se reintentará con el mismo identificador."
        )
    state = answer.get("state")
    if state not in ("failed", "invalid", "completed"):
        return _status(
            row, ready=True, reason="Esperando un recibo identificable del proveedor."
        )
    received = clock()
    if not math.isfinite(received) or received < row["created"]:
        return _status(row, reason="El reloj del HP no permite fechar el recibo.")
    counts = program = digest = echoed = agreement = None
    if state == "completed":
        echo = answer.get("circuit_echo_sha256")
        if (
            answer.get("chip_echoed") is True
            and (echo is None or echo == row["circuit_sha256"])
            and raw_counts(answer.get("counts"))
            and three_readouts(answer.get("transpiled"))
        ):
            counts = json.dumps(answer["counts"], sort_keys=True)
            program = answer["transpiled"]
            digest = hashlib.sha256(program.encode("utf-8")).hexdigest()
            echoed = int(answer.get("chip_echoed") is True)
            agreement = invariant_agreement(
                json.loads(row["energies"]), answer["counts"], SHOTS
            )
            state = "received" if received < row["expires"] else "late"
        else:
            state = "invalid"
    with db:
        db.execute(
            """UPDATE work SET state=?,received=?,counts=?,transpiled=?,transpiled_sha256=?,chip_echoed=?,
                      agreement=?,circuit_echo_sha256=? WHERE input_hash=? AND state='pending'""",
            (
                state,
                received,
                counts,
                program,
                digest,
                echoed,
                agreement,
                answer.get("circuit_echo_sha256"),
                row["input_hash"],
            ),
        )
    reason = (
        "Comparación de la moda bajo todas las permutaciones de bits."
        if counts
        else "El proveedor no ha acreditado una medición utilizable."
    )
    return _status(_latest(db), ready=True, reason=reason)


def tick(directory, provider=None, clock=time.time):
    """At most one submission or one poll. A crash or uncertain POST never triggers another POST."""
    directory = Path(directory)
    provider = provider if provider is not None else QuafuSQC(clock=clock)
    with closing(sqlite3.connect(directory / DATABASE, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute(SCHEMA)
        latest = _latest(db)
        if latest and latest["state"] == "pending":
            return _poll(db, latest, provider, clock)
        if latest and latest["state"] in ("unknown", "reserved"):
            return _status(
                latest,
                reason="El envío anterior debe conciliarse con la consola de SQCLab.",
            )
        try:
            health = provider.readiness()
        except Exception:  # noqa: BLE001 - Do not expose authentication or provider internals.
            return _status(latest, reason="Quafu-SQC no ha confirmado el acceso.")
        if health.get("ready") is not True:
            return _status(
                latest,
                reason=health.get(
                    "reason", "Falta acceso de investigación confirmado."
                ),
            )
        selected_at = clock()
        try:
            plan = _weekly(directory, selected_at)
        except ValueError, KeyError, TypeError, ArithmeticError, sqlite3.Error:
            return _status(
                latest, ready=True, reason="La propuesta semanal no se puede verificar."
            )
        if not plan:
            return _status(
                latest, ready=True, reason="No hay propuesta semanal vigente."
            )
        with db:
            db.execute("BEGIN IMMEDIATE")
            latest = _latest(db)
            now = clock()
            if latest and latest["state"] in ("unknown", "pending", "reserved"):
                return _status(
                    latest, ready=True, reason="Otra consulta ya reservó el envío."
                )
            from learning.qwen_rules import margin
            if plan.expires-now < margin('quafu','Quafu-SQC',now):
                return _status(latest,ready=True,reason='Margen de entrega validado por Qwen.')
            if not selected_at <= now < plan.expires or (
                latest and now - latest["attempted"] < DAY
            ):
                return _status(
                    latest,
                    ready=True,
                    reason="Esperando la siguiente ventana de investigación.",
                )
            prior = db.execute(
                "SELECT state FROM work WHERE input_hash=?", (plan.key,)
            ).fetchone()
            if prior and prior["state"] != "refused":
                return _status(
                    latest,
                    ready=True,
                    reason="La propuesta semanal ya cuenta con un intento físico.",
                )
            db.execute(
                """INSERT INTO work(input_hash,created,attempted,expires,energies,state) VALUES(?,?,?,?,?,'reserved')
                          ON CONFLICT(input_hash) DO UPDATE SET attempted=excluded.attempted,state='reserved'
                          WHERE work.state='refused'""",
                (plan.key, now, now, plan.expires, json.dumps(plan.spec["energies"])),
            )
        job_id = backend = digest = None
        try:
            if not now <= clock() < plan.expires:
                state = "refused"
            else:
                handle = provider.submit(
                    {
                        **plan.spec,
                        "valid_from_epoch": now,
                        "valid_until_epoch": plan.expires,
                    },
                    SHOTS,
                )
                job_id, backend, digest = (
                    handle.get(k) for k in ("job_id", "backend", "circuit_sha256")
                )
                if (
                    not valid_job(job_id)
                    or backend not in CHIPS
                    or not isinstance(digest, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", digest)
                ):
                    raise ValueError("Identidad incompleta")
                state = "pending"
        except Exception as exc:  # noqa: BLE001 - Only retry a definitively unsent request.
            state = (
                "refused"
                if getattr(exc, "definitely_not_submitted", False) is True
                else "unknown"
            )
            job_id = backend = digest = None
        with db:
            db.execute(
                "UPDATE work SET state=?,job_id=?,backend=?,circuit_sha256=? WHERE input_hash=?",
                (state, job_id, backend, digest, plan.key),
            )
        return _status(
            _latest(db),
            ready=True,
            reason="Los resultados de 1.024 disparos se registran en un estudio independiente.",
        )
