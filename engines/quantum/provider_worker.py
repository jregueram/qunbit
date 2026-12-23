"""Free multi-provider submissions for live, side-bound paper opportunities."""

import json
import sqlite3
from contextlib import closing

from engines.quantum import provider_live as live
from engines.quantum.adaptive_dispatch import latency_budget
from engines.quantum.belenos_budget import can_reserve
from engines.quantum.belenos_live import FILE, connect, initialize
from engines.quantum.belenos_worker import (
    BACKOFF,
    INTERVAL,
    LIMIT,
    dispatch_allowed,
    planned_candidate,
)
from engines.quantum.ibm_provider import SHOTS
from paper_trading.v2_market import stamp

MIN_IQM = 90
MIN_OPEN = 70
MAX_DAILY = 2


def ready_ibm(directory, rows, now):
    """Match the whole physical model and bar history against an accepted IBM hardware job."""
    path = directory / "qpu-evidence.sqlite3"
    if not path.is_file():
        return []
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
    ) as db:
        records = db.execute(
            """SELECT status,backend,specs,counts,completed FROM jobs WHERE created<=? AND expires>?
            AND job_id IS NOT NULL AND status IN ('pending','completed')""",
            (now, now),
        ).fetchall()
    matched = []
    for row in rows:
        for state, backend, encoded, rawcounts, completed in records:
            spec = json.loads(row["spec"])
            if (
                not isinstance(backend, str)
                or not backend.startswith("ibm_")
                or "simulator" in backend
            ):
                continue
            batch = json.loads(encoded)
            if batch.get(row["instrument"]) != spec:
                continue
            if state == "completed" and (
                completed is None
                or completed > now
                or not live.quality(
                    spec,
                    (json.loads(rawcounts or "{}") or {}).get(row["instrument"]),
                    batch_assets=len(batch),
                )["accepted"]
            ):
                continue
            matched.append(row)
            break
    return matched


def remaining_slot(db, provider, now):
    pending = db.execute(
        """SELECT 1 FROM provider_submissions WHERE provider=?
       AND state IN ('submitting','pending') LIMIT 1""",
        (provider,),
    ).fetchone()
    times = db.execute(
        "SELECT started FROM provider_submissions WHERE provider=? AND state!='refused' AND started>? ORDER BY started DESC",
        (provider, now - INTERVAL),
    ).fetchall()
    return (
        not pending
        and len(times) < (1 if provider == live.QUAFU else MAX_DAILY)
        and (not times or now - times[0][0] >= BACKOFF)
    )


def iqm_slot(db, key, now):
    existing = db.execute(
        "SELECT state FROM provider_submissions WHERE provider=? AND input_hash=?",
        (live.IQM, key),
    ).fetchone()
    if not existing:
        return remaining_slot(db, live.IQM, now)
    if existing[0] == "pending":
        return True
    return bool(
        db.execute(
            """SELECT 1 FROM provider_results WHERE provider=? AND input_hash=?
        AND received<=? AND expires>? AND json_extract(quality,'$.accepted')=1""",
            (live.IQM, key, now, now),
        ).fetchone()
    )


def belenos_slot(db, directory, key, now):
    row = db.execute(
        "SELECT job_id,state FROM submissions WHERE input_hash=?", (key,)
    ).fetchone()
    if row:
        if row["state"] == "pending":
            return True
        return bool(
            db.execute(
                """SELECT 1 FROM results WHERE input_hash=? AND received<=? AND expires>?
            AND json_extract(quality,'$.accepted')=1""",
                (key, now, now),
            ).fetchone()
        )
    if db.execute(
        "SELECT 1 FROM submissions WHERE state IN ('pending','submitting') LIMIT 1"
    ).fetchone():
        return False
    return dispatch_allowed(db, directory, now, strict=True)


def shared_opportunity(db, now):
    """Pin one side-bound market circuit until expiry across concurrent workers."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        held = db.execute("""SELECT o.*,p.speculative,p.margin FROM dispatch_cohort c
            JOIN opportunities o USING(input_hash) JOIN priority p USING(input_hash)
            WHERE c.slot=1 AND o.created<=? AND c.expires>?""", (now, now)).fetchone()
        if held:
            return held
        rows = db.execute("""SELECT o.*,p.speculative,p.margin FROM opportunities o
            JOIN priority p USING(input_hash) WHERE o.created<=? AND o.expires>?
            ORDER BY p.speculative,p.margin DESC,o.expires DESC,o.input_hash LIMIT 64""",
            (now, now+30))
        row = planned_candidate(rows, require_effect=False)
        if row:
            db.execute("INSERT OR REPLACE INTO dispatch_cohort VALUES(1,?,?)",
                       (row["input_hash"], row["expires"]))
        return row


def shared_ibm_offers(directory, offers, now):
    if not offers or not (directory / FILE).is_file():
        return []
    with closing(connect(directory)) as db:
        initialize(db)
        row = shared_opportunity(db, now)
    if row is None or row["expires"] <= now + MIN_IQM:
        return []
    spec = json.loads(row["spec"])
    return [offer for offer in offers if offer[2].get(row["instrument"]) == spec]


def status(name, state, reason, row=None, **extra):
    result = {
        "provider": name,
        "mode": "paper",
        "state": state,
        "reason": reason,
        "ready": True,
        "shots": 0,
        "agreement": None,
        "job_id": None,
        "backend": None,
    }
    if row:
        for field in ("job_id", "backend", "input_hash", "instrument", "side"):
            if field in row.keys():
                result[field] = row[field]
        result["valid_until"] = stamp(row["expires"])
    return dict(result, **extra)


def wait_group(name, reason="Esperando una propuesta con datos de mercado vigentes."):
    return status(
        name,
        "Esperando oportunidad compartida",
        reason,
    )


def report_result(name, row):
    q = json.loads(row["quality"])
    on_time = row["received"] < row["expires"]
    if not on_time:
        state, reason = (
            "Medición recibida fuera de plazo",
            "La medición llegó después del cierre de la oportunidad.",
        )
    elif q["accepted"]:
        state, reason = (
            "Dictamen físico recibido",
            f"Objetivo físico del {q['target_pct']} %.",
        )
    else:
        state, reason = (
            "Medición física inconclusa",
            f"El histograma no superó el control estadístico ({q['reason']}).",
        )
    return status(
        name,
        state,
        reason,
        row,
        shots=sum(json.loads(row["counts"]).values()),
        received_at=stamp(row["received"]),
        accepted=q["accepted"] and on_time,
        target_pct=q["target_pct"],
    )


def poll(db, name, adapter, row, clock):
    raw = adapter.get() if hasattr(adapter, "get") else adapter
    query = getattr(raw, "poll_live", raw.poll)
    try:
        result = query(row["job_id"], row["backend"])
    except Exception:
        return status(
            name,
            "En cola de hardware",
            "Se reintentará la lectura del mismo trabajo.",
            row,
        )
    if name == live.QUAFU and result["state"] == "completed":
        echo = result.get("circuit_echo_sha256")
        if (result.get("chip_echoed") is not True or not row["detail"]
                or echo is not None and row["detail"] != echo):
            result = {"state":"invalid","counts":{}}
    if result["state"] == "completed":
        end = clock()
        counts = result["counts"]
        q = live.quality(json.loads(row["spec"]), counts,provider=name)
        with db:
            db.execute(
                "INSERT INTO provider_results VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    name,
                    row["input_hash"],
                    row["instrument"],
                    row["side"],
                    row["expires"],
                    end,
                    row["job_id"],
                    row["backend"],
                    json.dumps(counts),
                    json.dumps(q, allow_nan=False),
                ),
            )
            db.execute(
                "UPDATE provider_submissions SET state='completed' WHERE provider=? AND input_hash=?",
                (name, row["input_hash"]),
            )
        return report_result(
            name,
            db.execute(
                "SELECT * FROM provider_results WHERE provider=? AND input_hash=?",
                (name, row["input_hash"]),
            ).fetchone(),
        )
    if result["state"] not in ("failed","invalid","unverified"):
        return status(
            name,
            "En cola de hardware",
            "El proveedor conserva la solicitud física.",
            row,
        )
    with db:
        db.execute(
            "UPDATE provider_submissions SET state='failed' WHERE provider=? AND input_hash=?",
            (name, row["input_hash"]),
        )
    return status(
        name,
        "Trabajo fallido",
        "El proveedor terminó el trabajo sin un histograma verificable.",
        row,
    )


def tick(directory, name, providers, clock):
    """Return None if the ordinary shadow worker can safely use this turn."""
    if not (directory / FILE).exists():
        return wait_group(name) if live.requires_all(directory) else None
    now = clock()
    strict = live.requires_all(directory)
    with closing(connect(directory)) as db:
        initialize(db)
        live.initialize(db)
        active = db.execute(
            """SELECT s.*,o.instrument,o.side,o.expires,o.spec FROM provider_submissions s
            JOIN opportunities o USING(input_hash) WHERE s.provider=? AND s.state IN ('pending','submitting')
            ORDER BY started LIMIT 1""",
            (name,),
        ).fetchone()
        if active:
            if active["state"] == "submitting":
                return status(
                    name,
                    "Envío pendiente de conciliación",
                    "Se mantiene la reserva para impedir envíos duplicados.",
                    active,
                )
            return poll(db, name, providers[name], active, clock)
        previous = db.execute(
            "SELECT * FROM provider_results WHERE provider=? ORDER BY received DESC LIMIT 1",
            (name,),
        ).fetchone()
        idle = (
            report_result(name, previous)
            if previous
            else (wait_group(name) if strict else None)
        )
        if not remaining_slot(db, name, now):
            return idle
        base = MIN_IQM if name == live.IQM else MIN_OPEN
        min_time = latency_budget(db, name, now, base)['recommended_min_remaining_s']
        from learning.qwen_rules import margin
        min_time = max(min_time, margin('providers',name,now))
        if strict:
            shared = shared_opportunity(db, now)
            if shared is None:
                return dict(wait_group(name, "Sin candidatura operable vigente con circuito resoluble."), study_eligible=True)
            if shared["expires"] <= now + min_time:
                return wait_group(name, f"El circuito compartido vence antes del margen de {min_time} s de este proveedor.")
            rows = [shared]
        else:
            rows = db.execute("""SELECT o.*,p.speculative,p.margin FROM opportunities o JOIN priority p USING(input_hash)
                WHERE created<=? AND expires>? AND NOT EXISTS(SELECT 1 FROM provider_submissions s
                WHERE s.input_hash=o.input_hash AND s.provider=?) ORDER BY p.speculative,p.margin DESC,
                expires DESC,o.input_hash LIMIT 64""",(now,now+min_time,name)).fetchall()
        if name == live.QUAFU:
            rows = [r for r in rows if len(json.loads(r["spec"])["energies"]) == 8]
        row = planned_candidate(rows, require_effect=not strict)
        if row is None:
            if strict:
                return wait_group(name, "Este circuito no es compatible con el procesador.")
            if name == live.OPEN and idle:
                return dict(idle, study_eligible=True)
            return idle
        adapter = providers[name]
        if name == live.IQM:
            from engines.quantum.setup_free import LocalAccount
            from engines.quantum.iqm_free import IQMFree
            iqm = adapter.get() if isinstance(adapter, LocalAccount) else adapter
            if isinstance(iqm, IQMFree):
                iqm.previous_backend = previous["backend"] if previous else None
        check = adapter.readiness()
        if not check.get("ready"):
            return status(
                name,
                "Acceso gratuito pendiente",
                check.get("reason", "No hay acceso gratuito acreditado."),
                row,
                ready=False,
            )
        key = row["input_hash"]
        spec = json.loads(row["spec"])
        circuit = {k: spec[k] for k in ("energies", "gamma", "beta")}
        if name == live.QUAFU:
            circuit["probabilities"] = spec["probabilities"]
        circuit["valid_until_epoch"] = row["expires"]
        if clock() + min_time - 15 >= row["expires"]:
            return idle
        with db:
            inserted = db.execute(
                """INSERT OR IGNORE INTO provider_submissions(provider,input_hash,started,state)
            VALUES(?,?,?,'submitting')""",
                (name, key, clock()),
            ).rowcount
        if not inserted:
            return idle
        try:
            if name == live.OPEN:
                handle = adapter.get().submit(circuit, SHOTS, pre_create=lambda _: clock()+15 < row["expires"])
            else:
                handle = adapter.submit(circuit, live.shots_for(name))
            job = handle["job_id"]
            backend = handle["backend"]
            if not live.job_ok(name, job) or not live.physical_backend(name, backend):
                raise ValueError("Identidad inválida")
        except Exception as exc:
            known = getattr(exc, "definitely_not_submitted", False) is True
            if known:
                with db:
                    db.execute(
                        "UPDATE provider_submissions SET state='refused',detail=? WHERE provider=? AND input_hash=?",
                        (type(exc).__name__, name, key),
                    )
            return status(
                name,
                "Envío rechazado" if known else "Envío pendiente de conciliación",
                "No se creó un trabajo con acceso gratuito verificado."
                if known
                else "El proveedor no confirmó el identificador.",
                row,
            )
        with db:
            db.execute(
                "UPDATE provider_submissions SET state='pending',job_id=?,backend=?,detail=? WHERE provider=? AND input_hash=?",
                (job, backend, handle.get("circuit_sha256"), name, key),
            )
        return status(
            name,
            "En cola de hardware",
            "La propuesta paper se envió al procesador físico.",
            row,
            job_id=job,
            backend=backend,
        )
