"""Submit live paper candidates to Belenos and persist their measured exposure targets."""

import json
import os
import sqlite3
import subprocess
from contextlib import closing
from uuid import UUID

from learning.qwen_rules import margin as validated_margin
from engines.quantum.adaptive_dispatch import latency_budget
from engines.quantum.belenos_budget import reserve
from engines.quantum.belenos_live import connect, initialize, physical_quality
from engines.quantum.belenos_receipt import ROOT, get_job
from engines.quantum.decision_quality import evaluate_readout
from engines.quantum.ibm_provider import SHOTS
from engines.quantum.quandela_cloud import HOST
from paper_trading.v2_market import stamp

BACKEND = "qpu:belenos"
LIMIT = 35
MIN_REMAINING = LIMIT + 15
# Spread the small monthly Explorer allocation over distinct sessions.
INTERVAL = 24 * 3600
BACKOFF = 5 * 60


def has_impact(directory, job_id):
    """Consult only the observed decision difference, never subsequent market returns."""
    for db_name in ("paper_v2.sqlite3", "universe-strategy.sqlite3"):
        path = directory / db_name
        if not path.is_file():
            continue
        try:
            with closing(
                sqlite3.connect(
                    path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2
                )
            ) as db:
                row = db.execute(
                    """SELECT 1 FROM belenos_decisions WHERE job_id=?
                    AND outcome IN ('cantidad_reducida','veto_belenos') LIMIT 1""",
                    (job_id,),
                ).fetchone()
                if row:
                    return True
        except sqlite3.OperationalError:
            continue
    return False


def dispatch_allowed(db, directory, now, *, strict):
    recent = db.execute("SELECT started,job_id,input_hash FROM submissions WHERE started>? ORDER BY started DESC",
                        (now - INTERVAL,)).fetchall()
    if recent and now - recent[0]["started"] < BACKOFF:
        return False
    return len(recent) < 2 and not any(has_impact(directory, r["job_id"]) for r in recent)


def planned_candidate(rows, *, require_effect=True):
    """Avoid spending scarce shots on a proposal that is ambiguous even at design time."""
    best = None
    best_rank = None
    for row in rows:
        spec = json.loads(row["spec"])
        p = spec["probabilities"]
        counts = [int(x * SHOTS) for x in p]
        for i in sorted(
            range(len(p)), key=lambda i: p[i] * SHOTS - counts[i], reverse=True
        )[: SHOTS - sum(counts)]:
            counts[i] += 1
        bits = (len(p) - 1).bit_length()
        histogram = {format(i, f"0{bits}b"): n for i, n in enumerate(counts)}
        forecast = evaluate_readout(
            spec["energies"],
            p,
            histogram,
            SHOTS,
            targets=spec["targets_pct"], model_version=spec.get("model_version"),
            batch_assets=1,
        )
        if not forecast["accepted"]:
            continue
        if require_effect and row["side"] == "sell" and forecast["target_pct"] == 0:
            # The physical constraint is a floor on remaining exposure for sells.
            # A confirmed zero floor can never change a long-only paper sale.
            continue
        rank = (
            not row["speculative"],
            forecast["mode_gap"],
            row["margin"],
            row["expires"],
        )
        if best_rank is None or rank > best_rank:
            best, best_rank = row, rank
    return best


def sdk(data):
    process = subprocess.run(
        [
            str(ROOT / ".tools/qpu-quandela/Scripts/python.exe"),
            "-m",
            "engines.quantum.belenos_compiler",
        ],
        cwd=ROOT,
        input=json.dumps(data, allow_nan=False),
        capture_output=True,
        encoding="utf-8",
        timeout=45,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(process.stdout)


class Rejected(Exception):
    """The provider explicitly rejected the request before creating a job."""


def submit(payload, *, max_duration=LIMIT):
    import requests

    if type(max_duration) is not int or not 1 <= max_duration <= LIMIT:
        raise ValueError("Invalid hardware time limit")
    with requests.Session() as session:
        session.trust_env = False
        response = session.post(
            HOST + "/api/job",
            json=dict(payload, max_duration=max_duration),
            headers={"Authorization": "Bearer " + os.environ["QUNBIT_QUANDELA_TOKEN"]},
            allow_redirects=False,
            timeout=(3, 10),
        )
        if response.status_code in (400, 401, 403, 404):
            raise Rejected(f"HTTP {response.status_code}")
        if response.status_code != 200:
            raise OSError("Quandela no confirmó el trabajo.")
        return str(UUID(response.json()["job_id"]))


def view(base, row, state, reason, **additional):
    return dict(
        base,
        mode="paper",
        state=state,
        reason=reason,
        instrument=row["instrument"],
        input_hash=row["input_hash"],
        side=row["side"],
        backend=BACKEND,
        valid_until=stamp(row["expires"]),
        job_id=row["job_id"],
        **additional,
    )


def observed(base, row):
    quality = json.loads(row["quality"])
    reasons = {
        "invalid_readout": "El recuento no acredita el número de disparos.",
        "mode_unresolved": "La diferencia entre las dos alternativas más frecuentes no es concluyente.",
        "loss_sensitive_readout": "Las detecciones ausentes pueden cambiar el dictamen.",
        "not_classical_optimum": "La alternativa más frecuente no minimiza el objetivo.",
        "distribution_mismatch": "La distribución medida se aparta de la prevista por el circuito.",
        "no_energy_gain": "La medición no acredita una mejora sobre una asignación uniforme.",
    }
    if row["received"] >= row["expires"]:
        label, message = (
            "Medición recibida fuera de plazo",
            "La oportunidad ya había caducado al recibir la medición.",
        )
    elif quality["accepted"]:
        label, message = (
            "Dictamen físico recibido",
            f"Objetivo físico del {quality['target_pct']} % para esta oportunidad.",
        )
    else:
        label, message = (
            "Medición física inconclusa",
            reasons.get(
                quality["reason"], "El histograma no superó el control de calidad."
            ),
        )
    return view(
        base,
        row,
        label,
        f"{message} {quality.get('detected', 0)} detecciones válidas de {quality.get('provider_shots', 0)} disparos.",
        received_at=stamp(row["received"]),
        shots=quality.get("detected", 0),
        provider_shots=quality.get("provider_shots"),
        target_pct=quality.get("target_pct"),
        accepted=quality["accepted"] and row["received"] < row["expires"],
    )


def receive(db, row, base, clock, fetch, compile_sdk):
    job_id = row["job_id"]
    state = fetch("status", job_id)["status"]
    if state in ("waiting", "running", "suspended"):
        return view(
            base,
            row,
            "En cola de hardware",
            "Belenos está midiendo el circuito."
            if state == "running"
            else "Quandela conserva el trabajo en la cola.",
            ready=True,
        )
    if state == "completed":
        response = fetch("result", job_id)
        if str(response.get("job_id")) != job_id:
            raise ValueError("Identificador de trabajo inesperado")
        if not response.get("results"):
            return view(
                base,
                row,
                "En cola de hardware",
                "Quandela está publicando el histograma.",
                ready=True,
            )
        spec = json.loads(row["spec"])
        measured = compile_sdk(
            {"result": response["results"], "modes": len(spec["energies"])}
        )
        counts = measured["counts"]
        quality = physical_quality(spec, counts, response.get("shots"))
        quality.update(
            provider_shots=response.get("shots"),
            duration_seconds=response.get("duration"),
            detected=measured["detected"],
        )
        end = clock()
        with db:
            db.execute(
                "INSERT INTO results VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    row["input_hash"],
                    row["instrument"],
                    row["side"],
                    row["expires"],
                    end,
                    job_id,
                    BACKEND,
                    json.dumps(counts),
                    json.dumps(quality, allow_nan=False),
                ),
            )
            db.execute(
                "UPDATE submissions SET state='completed' WHERE input_hash=?",
                (row["input_hash"],),
            )
        return observed(
            base,
            db.execute(
                "SELECT * FROM results WHERE input_hash=?", (row["input_hash"],)
            ).fetchone(),
        )
    if state in ("error", "failed", "cancelled", "canceled", "deleted"):
        with db:
            db.execute(
                "UPDATE submissions SET state='failed',detail=? WHERE input_hash=?",
                (state, row["input_hash"]),
            )
        return view(
            base,
            row,
            "Trabajo sin medición",
            f"Estado comunicado por Quandela: {state}.",
        )
    return view(
        base,
        row,
        "Estado remoto pendiente",
        "Se volverá a consultar el mismo identificador.",
    )


def tick(
    directory,
    base,
    clock,
    *,
    compile_sdk=sdk,
    send=submit,
    fetch=get_job,
    budget=reserve,
):
    now = clock()
    if base.get("backend") == BACKEND and base.get("shots") and not base.get("mode"):
        historical = {
            key: base.get(key) for key in ("job_id", "shots", "state", "reason")
        }
        base = dict(
            base,
            mode="paper",
            historical_receipt=historical,
            job_id=None,
            shots=0,
            state="Esperando propuesta vigente",
            reason="A la espera de una oportunidad con tiempo y señal suficientes para una medición.",
        )
    with closing(connect(directory)) as db:
        initialize(db)
        active = db.execute("""SELECT o.*,s.job_id,s.state FROM submissions s JOIN opportunities o USING(input_hash)
                            WHERE s.state IN ('submitting','pending') ORDER BY s.started LIMIT 1""").fetchone()
        if active:
            if active["state"] == "submitting":
                return view(
                    base,
                    active,
                    "Envío pendiente de conciliación",
                    "La recepción del identificador quedó sin confirmar. Se conserva la reserva.",
                )
            try:
                return receive(db, active, base, clock, fetch, compile_sdk)
            except OSError, ValueError, KeyError, subprocess.SubprocessError:
                return view(
                    base,
                    active,
                    "En cola de hardware",
                    "La consulta del mismo trabajo se reintentará.",
                    ready=True,
                )
        latest = db.execute(
            "SELECT r.*,o.spec FROM results r JOIN opportunities o USING(input_hash) ORDER BY received DESC LIMIT 1"
        ).fetchone()
        if latest:
            old = json.loads(latest["quality"])
            if old.get("reason") == "invalid_readout" and "shots" not in old:
                # Preserve the original receipt time and failed assessment as provenance.
                new = physical_quality(
                    json.loads(latest["spec"]),
                    json.loads(latest["counts"]),
                    old.get("provider_shots"),
                )
                new.update(
                    initial_quality=old, duration_seconds=old.get("duration_seconds")
                )
                with db:
                    db.execute(
                        "UPDATE results SET quality=? WHERE input_hash=?",
                        (json.dumps(new), latest["input_hash"]),
                    )
                latest = dict(latest, quality=json.dumps(new))
            base = observed(base, latest)
        from engines.quantum.provider_live import requires_all
        strict = requires_all(directory)
        if not dispatch_allowed(db, directory, now, strict=strict):
            return base
        if base.get("platform_status") != "available" or base.get("backend") != BACKEND:
            return base
        rows = db.execute(
            """SELECT o.*,p.speculative,p.margin,NULL job_id FROM opportunities o JOIN priority p USING(input_hash)
            WHERE o.created<=? AND o.expires>? AND NOT EXISTS
              (SELECT 1 FROM submissions s WHERE s.input_hash=o.input_hash)
            ORDER BY p.speculative ASC, p.margin DESC, o.expires DESC, p.last_seen DESC,o.input_hash LIMIT 32""",
            (now, now + max(MIN_REMAINING, validated_margin("belenos","Quandela Cloud",now), latency_budget(db, "Quandela Cloud", now, MIN_REMAINING)["recommended_min_remaining_s"])),
        )
        if strict:
            from engines.quantum.provider_worker import shared_opportunity
            shared = shared_opportunity(db, now)
            rows = [r for r in rows if shared and r["input_hash"] == shared["input_hash"]]
        row = planned_candidate(rows, require_effect=not strict)
        if not row:
            return dict(base, awaiting_cohort=True) if strict else base
        spec = json.loads(row["spec"])
        try:
            payload = compile_sdk(
                {
                    "spec": spec,
                    "tag": "Qunbit-live-" + row["input_hash"][:32],
                    "shots": SHOTS,
                }
            )
        except OSError, ValueError, subprocess.SubprocessError:
            return view(
                base,
                row,
                "Compilación pendiente",
                "Perceval no ha preparado el circuito. La cuota sigue disponible.",
            )
        if clock() + LIMIT >= row["expires"]:
            return base
        if not budget(directory, row["input_hash"], LIMIT):
            return view(
                base,
                row,
                "Cuota gratuita sin reserva",
                "La cuota gratuita disponible no cubre un envío verificable.",
            )
        if clock() + LIMIT >= row["expires"]:
            return base
        with db:
            db.execute(
                "INSERT INTO submissions VALUES(?,?,'submitting',NULL,NULL)",
                (row["input_hash"], clock()),
            )
        # On an ambiguous POST the durable reservation prevents a repeat, even after restart.
        try:
            job_id = send(payload)
        except Rejected as error:
            with db:
                db.execute(
                    "UPDATE submissions SET state='failed',detail=? WHERE input_hash=?",
                    (str(error), row["input_hash"]),
                )
            return view(
                base, row, "Envío rechazado", f"Quandela rechazó el circuito ({error})."
            )
        except OSError, ValueError, KeyError:
            return view(
                base,
                row,
                "Envío pendiente de conciliación",
                "Quandela no confirmó el identificador.",
            )
        with db:
            db.execute(
                "UPDATE submissions SET state='pending',job_id=? WHERE input_hash=?",
                (job_id, row["input_hash"]),
            )
        return view(
            base,
            dict(row, job_id=job_id),
            "En cola de hardware",
            "Circuito de una oportunidad actual enviado a Belenos.",
            ready=True,
        )
