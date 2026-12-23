"""Observa circuitos de Qunbit en QPU externas. La única autoridad paper sigue en el motor."""

import argparse
import errno
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
from concurrent.futures import ALL_COMPLETED, FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from itertools import combinations
from pathlib import Path
from uuid import UUID

from agents.quantum_allocation import assess
from backend.authority import exclusive
from engines.quantum import strategic
from engines.quantum.decision_quality import FAMILY_ALPHA, evaluate_readout
from engines.quantum.ibm_provider import SHOTS
from engines.quantum.setup_free import LocalAccount
from paper_trading.v2_market import BAR_SECONDS, stamp

PROVIDERS = ("Open Quantum", "IQM Resonance")
from engines.quantum.quafu_classic import PROVIDER as QUAFU_CLASSIC, QuafuClassic

QUAFU = "Quafu-SQC"
QUANDELA = "Quandela Cloud"
STATUS_FILE = "quantum-free-pool-status.json"
DAY = 86400
STATES = {
    "reserved": "Envío pendiente de conciliación",
    "unknown": "Envío pendiente de conciliación",
    "pending": "En cola de hardware",
    "received": "Medición física recibida",
    "late": "Medición recibida fuera de plazo",
    "invalid": "Medición inválida",
    "failed": "Trabajo fallido",
    "refused": "Envío rechazado antes de crear el trabajo",
    "closed": "Envío conciliado sin medición",
}


@dataclass(frozen=True)
class Proposal:
    key: str
    instrument: str
    weekly: bool
    expires: float
    spec: dict


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)


def epoch(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Fecha sin zona")
    return parsed.timestamp()


def numeric_spec(fields):
    spec = {
        name: fields[name] for name in ("energies", "gamma", "beta", "probabilities")
    }
    size = len(spec["energies"])
    if (
        size not in (4, 8)
        or len(spec["probabilities"]) != size
        or not all(
            type(v) in (float, int) and math.isfinite(v)
            for v in [
                *spec["energies"],
                *spec["probabilities"],
                spec["beta"],
                spec["gamma"],
            ]
        )
        or any(p < 0 or p > 1 for p in spec["probabilities"])
        or not math.isclose(sum(spec["probabilities"]), 1, abs_tol=1e-8)
    ):
        raise ValueError("Especificación cuántica inválida")
    return spec


def weekly_proposal(row):
    """Rebuild the circuit and deadline from the frozen weekly source."""
    inputs, specs = json.loads(row["inputs"]), json.loads(row["specs"])
    week, known, recorded, expires = (
        row[k] for k in ("week_end", "known_at", "recorded_at", "expires")
    )
    if (
        set(specs) != {strategic.SYMBOL}
        or strategic.fingerprint(inputs, specs) != row["input_hash"]
        or inputs["week_end"] != week
        or week % strategic.WEEK != 0
        or not week <= known <= recorded < expires == week + strategic.WEEK
    ):
        raise ValueError("La huella o las fechas de la propuesta semanal no coinciden.")
    spec = numeric_spec(specs[strategic.SYMBOL])
    if len(spec["energies"]) != 8:
        raise ValueError("La cartera semanal requiere ocho estados.")
    return Proposal(row["input_hash"], "Cartera semanal", True, expires, spec)


def expanded_proposals(directory, now):
    """Reconstruct circuits from the already-screened catalogue at the original proposal time."""
    path = directory / "universe-strategy.sqlite3"
    if not path.is_file():
        return []
    with closing(readonly(path)) as db:
        db.execute("BEGIN")
        rows = db.execute(
            """SELECT market,proposed,signal FROM entry_probes
                WHERE due BETWEEN ? AND ? AND proposed BETWEEN ? AND ?
                ORDER BY due DESC,market,signal LIMIT 8""",
            (now + 900 - BAR_SECONDS - 30, now + 900, now - BAR_SECONDS - 30, now),
        ).fetchall()
        offered = {}
        for market, proposed, signal in rows:
            if market in offered:
                continue
            bars = db.execute(
                """SELECT close_at,close_price,known FROM bars WHERE market=?
                AND close_at<=? AND known<=? ORDER BY close_at DESC LIMIT 32""",
                (market, proposed, proposed),
            ).fetchall()[::-1]
            contiguous = []
            for bar in bars:
                if contiguous and bar[0] - contiguous[-1][0] != BAR_SECONDS:
                    contiguous.clear()
                contiguous.append(bar)
            if not contiguous or contiguous[-1][0] + BAR_SECONDS + 30 <= now:
                continue
            changed = db.execute(
                """SELECT 1 FROM bars WHERE market=? AND close_at BETWEEN ? AND ?
                   AND known>? AND known<=? LIMIT 1""",
                (market, contiguous[0][0], now, proposed, now),
            ).fetchone()
            if changed:
                continue
            fields = assess(contiguous, proposed)
            if not fields.get("probabilities"):
                continue
            spec = numeric_spec(fields)
            key = hashlib.sha256(
                strategic.canonical(
                    ["extended-v1", market, signal, contiguous, spec]
                ).encode()
            ).hexdigest()
            offered[market] = Proposal(
                key, market, False, contiguous[-1][0] + BAR_SECONDS + 30, spec
            )
    return list(offered.values())


def proposals(directory, now):
    """Solo propuestas ya observadas. No se consultan resultados económicos del estudio."""
    offered = []
    weekly_db = directory / "qpu-evidence.sqlite3"
    if weekly_db.is_file():
        with closing(readonly(weekly_db)) as db:
            db.row_factory = sqlite3.Row
            table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='strategic_proposals'"
            ).fetchone()
            row = (
                table
                and db.execute(
                    """SELECT * FROM strategic_proposals
                WHERE week_end<=known_at AND known_at<=recorded_at AND recorded_at<=? AND expires>?
                ORDER BY week_end DESC LIMIT 1""",
                    (now, now),
                ).fetchone()
            )
        if row:
            try:
                offered.append(weekly_proposal(row))
            except TypeError, ValueError, KeyError, OverflowError:
                pass  # An unverifiable weekly source must not suppress intraday observations.
    offered.extend(expanded_proposals(directory, now))
    intraday_db = directory / "paper_v2.sqlite3"
    if not intraday_db.is_file():
        return offered
    with closing(readonly(intraday_db)) as db:
        row = db.execute(
            "SELECT payload FROM quantum_reports ORDER BY signal_cycle DESC LIMIT 1"
        ).fetchone()
    if not row:
        return offered
    report = json.loads(row[0])
    asof = epoch(report["asof"])
    if (
        report.get("interval_s") != BAR_SECONDS
        or not asof <= now < asof + BAR_SECONDS + 30
    ):
        return offered
    for instrument, fields in sorted(report.get("assets", {}).items()):
        if not fields.get("proposal_hash") or not fields.get("probabilities"):
            continue
        close = epoch(fields["last_close_utc"])
        expires = close + BAR_SECONDS + 30
        if not close <= epoch(fields["known_at_utc"]) <= asof <= now < expires:
            continue
        spec = numeric_spec(fields)
        key = hashlib.sha256(
            strategic.canonical(
                [instrument, close, fields["proposal_hash"], spec]
            ).encode()
        ).hexdigest()
        offered.append(Proposal(key, instrument, False, expires, spec))
    return offered


def journal(directory):
    directory.mkdir(exist_ok=True, parents=True)
    with closing(sqlite3.connect(directory / "evidence.sqlite3")) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS work(
            provider TEXT NOT NULL, input_hash TEXT NOT NULL, instrument TEXT NOT NULL,
            weekly INTEGER NOT NULL, expires REAL NOT NULL, spec TEXT NOT NULL, created REAL NOT NULL,
            state TEXT NOT NULL, job_id TEXT, backend TEXT, received REAL, counts TEXT, quality TEXT,
            attempts INTEGER NOT NULL DEFAULT 1, last_attempt REAL NOT NULL,
            PRIMARY KEY(provider,input_hash), UNIQUE(provider,job_id))""")


def choose(db, name, offered, now, offset):
    from learning.qwen_rules import margin
    floor = margin('pool',name,now)
    offered = [p for p in offered if p.expires-now >= floor]
    used = {
        row[0]
        for row in db.execute(
            """SELECT input_hash FROM work WHERE provider=? AND expires>?
             AND (state!='refused' OR attempts>=2 OR last_attempt>?)""",
            (name, now, now - 60),
        )
    }
    for proposal in offered:
        if proposal.weekly and proposal.expires > now and proposal.key not in used:
            return proposal
    last = db.execute(
        "SELECT MAX(last_attempt),COUNT(*) FROM work WHERE provider=? AND weekly=0 AND state!='refused'",
        (name,),
    ).fetchone()
    if last[0] is not None and now - last[0] < DAY:
        return None
    fresh = [
        p for p in offered if not p.weekly and p.expires > now and p.key not in used
    ]
    expanded = [p for p in fresh if ":" in p.instrument]
    if expanded:
        fresh = expanded
    return fresh[(offset + last[1]) % len(fresh)] if fresh else None


def receipt(row):
    quality = json.loads(row["quality"] or "{}")
    result = {
        "job_id": row["job_id"],
        "backend": row["backend"],
        "state": STATES[row["state"]],
        "shots": quality.get("shots", 0),
        "agreement": quality.get("agreement"),
        "input_match_at_receipt": quality.get("input_match_at_receipt"),
        "input_hash": row["input_hash"],
        "instrument": row["instrument"],
        "received_at": stamp(row["received"]) if row["received"] is not None else None,
        "valid_until": stamp(row["expires"]),
    }
    if "input_match_at_receipt" in quality:
        result["reason"] = {
            True: "La misma propuesta intradía seguía disponible al recibir la medición.",
            False: "La propuesta intradía ya no figuraba con la misma huella al recibir la medición.",
            None: "La fuente intradía no permitió comprobar la huella al recibir la medición.",
        }[quality["input_match_at_receipt"]]
    return result


def advance(directory, name, provider, offered, now_fn, offset, *, current_input=None):
    status = {
        "provider": name,
        "ready": False,
        "state": "Sin configurar",
        "reason": "",
        "job_id": None,
        "backend": None,
        "agreement": None,
        "shots": 0,
    }
    with closing(sqlite3.connect(directory / "evidence.sqlite3", timeout=5)) as db:
        db.row_factory = sqlite3.Row
        latest = db.execute(
            "SELECT * FROM work WHERE provider=? ORDER BY created DESC LIMIT 1", (name,)
        ).fetchone()
        pending = db.execute(
            "SELECT * FROM work WHERE provider=? AND state='pending' ORDER BY created LIMIT 1",
            (name,),
        ).fetchone()
        if latest:
            status.update(receipt(latest))
        uncertain = db.execute(
            """SELECT * FROM work WHERE provider=? AND state IN ('unknown','reserved')
                                  ORDER BY created LIMIT 1""",
            (name,),
        ).fetchone()
        if uncertain:
            status.update(receipt(uncertain))
            status["reason"] = (
                "Comprueba la consola del proveedor para conciliar el envío antes de consumir más crédito."
            )
            return status
        if pending:
            status.update(receipt(pending))
            try:
                result = provider.poll(pending["job_id"], pending["backend"])
            except Exception:  # noqa: BLE001 - SDK transport errors must retain the remote job ID.
                status["reason"] = (
                    "La consulta se reintentará con el mismo identificador."
                )
                return status
            status["ready"] = True
            state = result["state"]
            if state == "pending":
                return status
            end = now_fn()
            counts = result.get("counts") if state == "completed" else None
            spec = json.loads(pending["spec"])
            quality = {}
            if state == "completed":
                quality = evaluate_readout(
                    spec["energies"],
                    spec["probabilities"],
                    counts,
                    SHOTS,
                    batch_assets=len(PROVIDERS),
                    state_indices=True,
                )
                if quality["reason"] == "invalid_readout":
                    state = "invalid"
                    counts = None
                else:
                    if (
                        not pending["weekly"]
                        and end < pending["expires"]
                        and current_input
                    ):
                        quality["input_match_at_receipt"] = current_input(
                            pending["input_hash"], end
                        )
                    quality["agreement"] = (
                        quality["modal_energy_regret"] == 0
                        if quality["mode_gap"] > 0
                        else None
                    )
                    state = "received" if end < pending["expires"] else "late"
            elif state != "failed":
                status["reason"] = (
                    "Estado remoto desconocido. Se conserva el identificador."
                )
                return status
            with db:
                db.execute(
                    """UPDATE work SET state=?,received=?,counts=?,quality=?
                              WHERE provider=? AND input_hash=?""",
                    (
                        state,
                        end,
                        json.dumps(counts),
                        json.dumps(quality),
                        name,
                        pending["input_hash"],
                    ),
                )
            status.update(
                receipt(
                    db.execute(
                        "SELECT * FROM work WHERE provider=? AND input_hash=?",
                        (name, pending["input_hash"]),
                    ).fetchone()
                )
            )
            return status
        try:
            ready = provider.readiness()
        except Exception:  # noqa: BLE001 - An unverified provider cannot consume credits.
            status["reason"] = "No se pudo verificar el acceso gratuito."
            return status
        status.update(ready=ready.get("ready") is True, reason=ready.get("reason", ""))
        if not status["ready"]:
            return status
        if latest is None:
            status["state"] = "Esperando propuesta vigente"
        offered = offered()
        now = now_fn()
        with db:
            db.execute("BEGIN IMMEDIATE")
            proposal = choose(db, name, offered, now, offset)
            if not proposal:
                return status
            db.execute(
                """INSERT INTO work(provider,input_hash,instrument,weekly,expires,spec,created,last_attempt,state)
                          VALUES(?,?,?,?,?,?,?,?,'reserved') ON CONFLICT(provider,input_hash) DO UPDATE SET
                          state='reserved',attempts=work.attempts+1,last_attempt=excluded.last_attempt
                          WHERE work.state='refused'""",
                (
                    name,
                    proposal.key,
                    proposal.instrument,
                    int(proposal.weekly),
                    proposal.expires,
                    strategic.canonical(proposal.spec),
                    now,
                    now,
                ),
            )
        # A reservation is durable before remote I/O. A lost reply never causes a second POST.
        try:
            circuit = {k: proposal.spec[k] for k in ("energies", "gamma", "beta")}
            circuit["valid_until_epoch"] = proposal.expires
            checked_at = now_fn()
            if checked_at >= proposal.expires or (
                not proposal.weekly
                and current_input
                and current_input(proposal.key, checked_at) is not True
            ):
                state, job, backend = "refused", None, None
            else:
                handle = provider.submit(circuit, SHOTS)
                job, backend = handle["job_id"], handle["backend"]
                if not all(isinstance(s, str) and s.strip() for s in (job, backend)):
                    raise ValueError("Identidad incompleta")
                state = "pending"
        except Exception as exc:  # noqa: BLE001 - A lost response must never repeat a submission.
            state = (
                "refused"
                if getattr(exc, "definitely_not_submitted", False) is True
                else "unknown"
            )
            job, backend = None, None
        with db:
            db.execute(
                "UPDATE work SET state=?,job_id=?,backend=? WHERE provider=? AND input_hash=?",
                (state, job, backend, name, proposal.key),
            )
        status.update(
            receipt(
                db.execute(
                    "SELECT * FROM work WHERE provider=? AND input_hash=?",
                    (name, proposal.key),
                ).fetchone()
            )
        )
        return status


def configured():
    from engines.quantum.iqm_free import IQMFree
    from engines.quantum.open_quantum import OpenQuantum
    from engines.quantum.quafu_sqc import QuafuSQC
    from engines.quantum.quandela_cloud import QuandelaCloud

    return {
        PROVIDERS[0]: LocalAccount("openquantum", OpenQuantum),
        PROVIDERS[1]: LocalAccount("iqm", IQMFree),
        QUAFU_CLASSIC: LocalAccount("quafu_classic", QuafuClassic),
        QUAFU: LocalAccount("quafu", QuafuSQC),
        QUANDELA: LocalAccount("quandela", QuandelaCloud),
    }


def quandela_status(adapter, private, clock):
    from engines.quantum.belenos_receipt import observe
    from engines.quantum.belenos_worker import tick

    info = adapter.readiness()
    labels = {
        "read_only": "Acceso de lectura verificado",
        "no_token": "Sin configurar",
        "invalid_platform": "Revisar el nombre del procesador",
        "access_denied": "Acceso denegado",
        "unavailable": "Servicio no disponible",
        "unverified": "Procesador sin verificar",
    }
    row = {
        "provider": QUANDELA,
        "state": labels[info["state"]],
        "reason": info["reason"],
        "platform_status": info.get("platform_status"),
        "backend": info.get("backend"),
        "ready": False,  # This worker can read platform access but cannot create jobs.
        "job_id": None,
        "shots": 0,
        "agreement": None,
    }
    return tick(private.parent, observe(private, row, clock()), clock)


from engines.quantum.observer_health import atomic_json, note, settle_market, publish_watch


def publish(directory, rows):
    payload = {"mode": "shadow", "updated_at": stamp(time.time()), "providers": rows}
    path = directory / STATUS_FILE
    atomic_json(path, payload)
    return payload


def weekly_readout(row, plan, source, now):
    """Validate persisted receipts independently of their stored quality or state label."""
    provider, job, backend = row["provider"], row["job_id"], row["backend"]
    if not all(isinstance(s, str) and s.strip() for s in (job, backend)):
        raise ValueError("Identidad del trabajo incompleta")
    created, received = row["created"], row["received"]
    if not (
        source["recorded_at"] <= created < plan.expires == row["expires"]
        and created <= received <= now
    ):
        raise ValueError("Cronología incompatible con la propuesta")
    on_time = received < plan.expires
    spec, counts = json.loads(row["spec"]), json.loads(row["counts"])
    if row["from_ibm"]:
        if (
            row["copies"] != 1
            or not backend.startswith("ibm_")
            or "fake" in backend
            or "simulator" in backend
        ):
            raise ValueError("Identidad física de IBM inválida o duplicada")
        if not created <= epoch(row["provider_finished"]) <= received:
            raise ValueError("Fin de IBM fuera de la ventana observada")
        if (
            strategic.fingerprint(json.loads(source["inputs"]), spec) != plan.key
            or set(counts) != {strategic.SYMBOL}
            or row["state"] != ("completed" if on_time else "expired")
        ):
            raise ValueError("Circuito, lote o estado de IBM incoherente")
        counts = counts[strategic.SYMBOL]
    else:
        if provider not in PROVIDERS or str(UUID(job)) != job:
            raise ValueError("Proveedor o identificador externo inválido")
        if provider == "IQM Resonance":
            from engines.quantum.iqm_free import PHYSICAL

            if backend not in PHYSICAL:
                raise ValueError("Procesador de IQM no reconocido")
        elif str(UUID(backend)) != backend:
            raise ValueError("Identidad del equipo de Open Quantum inválida")
        if strategic.canonical(spec) != strategic.canonical(plan.spec) or row[
            "state"
        ] != ("received" if on_time else "late"):
            raise ValueError("Circuito o estado externo incoherente")
    quality = evaluate_readout(
        plan.spec["energies"],
        plan.spec["probabilities"],
        counts,
        SHOTS,
        state_indices=True,
    )
    if quality["reason"] == "invalid_readout":
        raise ValueError("Histograma inválido")
    return {
        "proveedor": provider,
        "equipo": backend,
        "id": job,
        "mediciones": quality["shots"],
        "estado_modal": quality["modal_state"] if quality["mode_gap"] > 0 else None,
        "estado_optimo_clasico": quality["exact_state"],
        "lecturas_del_modo": max(counts.values()),
        "distancia_tv_al_ideal": quality["tv_distance"],
        "segundos_desde_registro": received - created,
        "recibido": stamp(received),
        "vence": stamp(plan.expires),
        "a_tiempo": on_time,
    }, counts


def weekly_comparison(directory):
    """Compare only verified receipts of the same frozen weekly proposal, even when late."""
    sources, rows = {}, []
    now = time.time()
    ibm = directory / "qpu-evidence.sqlite3"
    if ibm.is_file():
        with closing(readonly(ibm)) as db:
            db.row_factory = sqlite3.Row
            tables = {
                r[0]
                for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "strategic_proposals" in tables:
                for source in db.execute("SELECT * FROM strategic_proposals"):
                    sources[source["input_hash"]] = source
            if {"strategic_proposals", "jobs"} <= tables:
                rows.extend(
                    db.execute("""SELECT j.input_hash, 'IBM Quantum' AS provider, 1 AS from_ibm, j.specs AS spec,
                    j.counts, j.backend, j.job_id, j.completed AS received, j.created, j.expires,
                    j.status AS state, j.provider_finished,
                    (SELECT COUNT(*) FROM jobs k WHERE k.job_id=j.job_id) AS copies
                    FROM strategic_proposals p JOIN jobs j ON j.input_hash=p.input_hash
                    WHERE j.status IN ('completed','expired') AND j.completed IS NOT NULL
                    ORDER BY p.week_end""")
                )
    private = directory / "qpu-multiproveedor" / "evidence.sqlite3"
    if private.is_file():
        with closing(readonly(private)) as db:
            db.row_factory = sqlite3.Row
            rows.extend(
                db.execute("""SELECT *, 0 AS from_ibm FROM work WHERE weekly=1
                AND state IN ('received','late') ORDER BY created,provider""")
            )
    reports, histograms = {}, {}
    for row in rows:
        key = row["input_hash"]
        report = reports.setdefault(
            key,
            {
                "huella": key,
                "trabajos": [],
                "comparaciones": [],
                "excluidos": [],
            },
        )
        try:
            source = sources[key]
            receipt_info, counts = weekly_readout(
                row, weekly_proposal(source), source, now
            )
        except ValueError, KeyError, TypeError, OverflowError:
            report["excluidos"].append(
                {"proveedor": row["provider"], "id": row["job_id"]}
            )
            continue
        report["trabajos"].append(receipt_info)
        histograms.setdefault(key, []).append((receipt_info, counts))
    for key, devices in histograms.items():
        # Weekly circuits have eight states. Bound every subset probability on all
        # three planned providers before comparing any pair of empirical distributions.
        subsets = 2**8 - 2
        pair_radius = 2 * math.sqrt(
            math.log(subsets * (len(PROVIDERS) + 1) / FAMILY_ALPHA) / (2 * SHOTS)
        )
        for (left, counts1), (right, counts2) in combinations(devices, 2):
            distance = sum(
                abs(counts1.get(k, 0) - counts2.get(k, 0))
                for k in counts1.keys() | counts2.keys()
            ) / (2 * SHOTS)
            reports[key]["comparaciones"].append(
                {
                    "proveedores": [left["proveedor"], right["proveedor"]],
                    "distancia_tv": distance,
                    "intervalo_tv_95": [
                        max(0.0, distance - pair_radius),
                        min(1.0, distance + pair_radius),
                    ],
                    "ambos_a_tiempo": left["a_tiempo"] and right["a_tiempo"],
                }
            )
    return list(reports.values())


def poll_delay(row, now):
    """Only accelerate receipt retrieval for an identified, healthy job near expiry."""
    if row.get("provider") in (*PROVIDERS, QUAFU) and row.get("mode") == "paper":
        if row.get("state") in (STATES["pending"], "Esperando oportunidad compartida"):
            return 5
    if row.get("provider") == QUANDELA and row.get("platform_status") == "available":
        if row.get("awaiting_cohort") or row.get("state") in (STATES["pending"], "Esperando propuesta vigente"):
            return 5
        if not row.get("mode") and row.get("shots"):
            return 15
    if not row.get("job_id") or row["state"] != STATES["pending"]:
        return 60
    if row["ready"] and row.get("valid_until"):
        remaining = epoch(row["valid_until"]) - now
        if remaining > 0:
            return min(20, max(5, remaining / 2))
    return 20


def run(directory, providers, *, watch=False, clock=time.time):
    private = directory / "qpu-multiproveedor"

    def current_input(key, at):
        try:
            from engines.quantum.market_pool import supplemental_offers
            return any(p.key == key for p in (*proposals(directory, at), *supplemental_offers(directory, at)) if not p.weekly)
        except sqlite3.Error, OSError, KeyError, TypeError, ValueError, ArithmeticError:
            return None

    def quafu_worker(adapter):
        from market_replay import quafu_forward
        from engines.quantum import provider_worker
        if isinstance(adapter, LocalAccount):
            from engines.quantum.quafu_sqc import credential, Unavailable
            adapter.get()
            try:
                credential()
            except Unavailable as exc:
                return provider_worker.status(QUAFU,"Acceso pendiente",str(exc),ready=False)
        path = directory / quafu_forward.DATABASE
        if path.exists():
            with closing(readonly(path)) as db:
                row = db.execute("SELECT state,attempted FROM work ORDER BY created DESC LIMIT 1").fetchone()
            if row and row[0] in ("reserved","unknown","pending"):
                return quafu_forward.tick(directory, adapter, clock)
            if row and row[0] != "refused" and clock()-row[1]<quafu_forward.DAY:
                return provider_worker.status(QUAFU,"Cupo diario reservado","El último circuito semanal consumió el turno diario.")
        state = provider_worker.tick(directory, QUAFU, providers, clock)
        if state is not None:
            return state
        live_path = directory / "belenos-live.sqlite3"
        if live_path.exists():
            with closing(readonly(live_path)) as db:
                attempted = db.execute(
                    "SELECT 1 FROM provider_submissions WHERE provider=? AND state!='refused' AND started>? LIMIT 1",
                    (QUAFU, clock() - quafu_forward.DAY),
                ).fetchone()
            if attempted:
                return provider_worker.status(QUAFU, "Cupo diario reservado", "El turno diario se asignó a una oportunidad paper.")
        return quafu_forward.tick(directory, adapter, clock)

    def gate_worker(name, adapter, offered, index):
        from engines.quantum.provider_worker import tick

        ordinary_offers = offered
        if name == "Open Quantum":
            # The adapter requires Spark-only funds, a current quote and public-circuit consent.
            from engines.quantum.market_pool import supplemental_offers
            def offered():
                return [*ordinary_offers(), *supplemental_offers(directory, clock())]

        # A previous shadow submission must still be reconciled, including after a policy change.
        with closing(readonly(private / "evidence.sqlite3")) as db:
            legacy = db.execute(
                "SELECT 1 FROM work WHERE provider=? AND state IN ('pending','unknown','reserved') LIMIT 1",
                (name,),
            ).fetchone()
        if name in PROVIDERS and not legacy:
            live = tick(directory, name, providers, clock)
            if live is not None:
                if not live.get("study_eligible"):
                    return live
                # A study has its own journal, reservations and quota. It never authorizes an order.
                candidates = [p for p in offered() if p.expires > clock() + 90]
                if not candidates:
                    return live
                study = min(candidates, key=lambda p: (not p.weekly, -p.expires, p.key))
                result = advance(private, name, adapter, lambda: [study], clock, 0,
                                 current_input=current_input)
                return dict(result, scope="study_only", order_authority=False)
        result = advance(private, name, adapter, offered, clock, index, current_input=current_input)
        return dict(result, scope="study_only", order_authority=False)

    # Keep account checks, sampling and research receipts off the operational dispatch threads.
    from engines.quantum.expansion_worker import cycle as market_cycle
    market_future = None
    market_started = None
    market_stale = False
    next_market_tick = 0.0
    with exclusive(private), ThreadPoolExecutor(max_workers=len(providers) + int(watch)) as pool:
        journal(private)
        pending = {}
        due = dict.fromkeys(providers, time.monotonic())
        heartbeat = time.monotonic() + 2
        rows = {
            name: {
                "provider": name,
                "ready": False,
                "state": "Comprobando acceso",
                "reason": "",
                "job_id": None,
                "backend": None,
                "shots": 0,
                "agreement": None,
            }
            for name in providers
        }
        while True:
            captured = []
            offer_lock = threading.Lock()

            def offered(cache=captured, lock=offer_lock):
                with lock:
                    if not cache:
                        cache.append(proposals(directory, clock()))
                    return cache[0]

            current = time.monotonic()
            if watch and market_future is not None and market_future.done():
                settle_market(directory, market_future, clock)
                market_future = None
                next_market_tick = current + 60
            elif watch and market_future is not None and market_started is not None and current - market_started >= 300 and not market_stale:
                note(directory, 'market', 'busy_over_300s', clock=clock)
                market_stale = True
            if watch and market_future is None and current >= next_market_tick:
                market_future = pool.submit(market_cycle, directory)
                market_started = current
                market_stale = False
                note(directory, 'market', 'running', clock=clock)
            for index, (name, adapter) in enumerate(providers.items()):
                if name in pending or due[name] > current:
                    continue
                if name == QUANDELA:
                    pending[name] = pool.submit(quandela_status, adapter, private, clock)
                elif name == QUAFU_CLASSIC:
                    pending[name] = pool.submit(adapter.readiness)
                elif name == QUAFU:
                    pending[name] = pool.submit(quafu_worker, adapter)
                else:
                    pending[name] = pool.submit(gate_worker, name, adapter, offered, index)
            wake = min([heartbeat, *(due[n] for n in providers if n not in pending)])
            timeout = max(0, wake - time.monotonic())
            if pending:
                wait(
                    pending.values(),
                    timeout=timeout if watch else None,
                    return_when=FIRST_COMPLETED if watch else ALL_COMPLETED,
                )
            elif watch:
                time.sleep(timeout)
            changed = False
            for name in list(pending):
                if pending[name].done():
                    try:
                        rows[name] = pending[name].result()
                    except Exception:  # noqa: BLE001 - Keep the other providers running and redact SDK exceptions.
                        rows[name].update(
                            ready=False,
                            state="Error del observador",
                            reason="No se ha podido conciliar el diario del proveedor.",
                            job_id=None,
                            backend=None,
                            shots=0,
                            agreement=None,
                        )
                    del pending[name]
                    due[name] = time.monotonic() + poll_delay(rows[name], clock())
                    changed = True
            if changed or time.monotonic() >= heartbeat:
                if not watch:
                    return publish(directory, list(rows.values()))
                publish_watch(directory, list(rows.values()), publish, clock)
                heartbeat = time.monotonic() + 60


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    for flag in ("--watch", "--once", "--status", "--comparar"):
        group.add_argument(flag, action="store_true")
    group.add_argument(
        "--cerrar-envio-conciliado",
        nargs=2,
        metavar=("PROVEEDOR", "HUELLA"),
        help="Registra que el operador comprobó en la consola que un envío incierto ya no está en curso.",
    )
    parser.add_argument("--data", type=Path, default=Path("data/qunbit-v02"))
    args = parser.parse_args()
    if args.comparar:
        print(json.dumps(weekly_comparison(args.data), ensure_ascii=False))
        return
    if args.cerrar_envio_conciliado:
        name, key = args.cerrar_envio_conciliado
        if name not in (*PROVIDERS, QUAFU):
            parser.error("Indica el nombre del proveedor que figura en el estado.")
        if name == QUAFU:
            from market_replay.quafu_forward import DATABASE

            private = args.data / DATABASE
            query = """UPDATE work SET state='closed',received=:now
                       WHERE input_hash=:key AND state IN ('reserved','unknown')
                       AND attempted<:cutoff"""
        else:
            private = args.data / "qpu-multiproveedor" / "evidence.sqlite3"
            query = """UPDATE work SET state='closed',received=:now
                       WHERE provider=:name AND input_hash=:key AND state IN ('reserved','unknown')
                       AND last_attempt<:cutoff"""
        with (
            closing(
                sqlite3.connect(private.resolve().as_uri() + "?mode=rw", uri=True)
            ) as db,
            db,
        ):
            # A reservation may belong to a live HTTP call. Wait past all adapter timeouts.
            now = time.time()
            changed = db.execute(
                query, {"now": now, "name": name, "key": key, "cutoff": now - 900}
            ).rowcount
        if changed != 1:
            parser.error(
                "Comprueba la huella, el estado del envío y que hayan transcurrido quince minutos."
            )
        print(
            "Comprobación manual registrada. Se conserva el historial sin reenviar el circuito."
        )
        return
    if args.status:
        path = args.data / STATUS_FILE
        print(
            path.read_text(encoding="utf-8")
            if path.is_file()
            else "Aún no hay diagnóstico."
        )
        return
    try:
        result = run(args.data, configured(), watch=args.watch)
        if result:
            print(json.dumps(result, ensure_ascii=False))
    except RuntimeError as error:
        if getattr(error.__cause__, "errno", None) not in (errno.EACCES, errno.EAGAIN):
            raise


if __name__ == "__main__":
    main()
