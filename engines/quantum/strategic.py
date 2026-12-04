"""Weekly BTC/ETH/PAXG paper-study proposals, using the existing IBM Open scheduler."""

import hashlib
import json
import math
from contextlib import closing
from datetime import datetime

from agents.quantum_allocation import solve
from engines.quantum.decision_quality import evaluate_readout
from engines.quantum.ibm_provider import SHOTS
from strategies.diversified import ASSETS, WEEK, WINDOW, allocation_problem

SYMBOL = "__strategic_portfolio__"
VERSION = "weekly-portfolio-qaoa-p1-v1"
SCHEMA = """CREATE TABLE IF NOT EXISTS strategic_proposals(
    input_hash TEXT PRIMARY KEY, week_end INTEGER NOT NULL UNIQUE,
    known_at REAL NOT NULL, recorded_at REAL NOT NULL, expires REAL NOT NULL,
    inputs TEXT NOT NULL, specs TEXT NOT NULL)"""
INTRADAY = "json_type(specs,'$.__strategic_portfolio__') IS NULL"


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(inputs, specs):
    return hashlib.sha256(canonical([inputs, specs]).encode()).hexdigest()


def propose(physical, *, week_end, known_at, history, current_weights, problem, source):
    """Freeze the first observed inputs for one weekly close; never replace a proposal."""
    now = physical.clock()
    if not (
        all(
            type(t) in (float, int) and math.isfinite(t)
            for t in (week_end, known_at, now)
        )
        and week_end % WEEK == 0
        and week_end <= known_at <= now < week_end + WEEK
    ):
        raise ValueError("Se requiere el último cierre semanal completo y observado.")
    if not isinstance(source, str) or not source.strip() or len(source) > 1024:
        raise ValueError("Falta la procedencia de los cierres semanales en CHF.")
    if set(history) != set(ASSETS) or any(len(history[a]) != WINDOW for a in ASSETS):
        raise ValueError(
            "Se requieren 40 cierres CHF de cada uno de los tres instrumentos."
        )
    prices = {a: [float(x) for x in history[a]] for a in ASSETS}
    weights = [float(w) for w in current_weights]
    verified = allocation_problem(prices, weights)
    if canonical(verified) != canonical(problem):
        raise ValueError(
            "La asignación no corresponde al historial y a los pesos indicados."
        )
    _, probabilities, gamma, beta = solve(tuple(verified["energies"]))
    inputs = {
        "version": VERSION,
        "week_end": int(week_end),
        "source": source,
        "history": prices,
        "current_weights": weights,
        "problem": verified,
    }
    specs = {
        SYMBOL: {
            "model": VERSION,
            "energies": verified["energies"],
            "probabilities": probabilities,
            "gamma": gamma,
            "beta": beta,
        }
    }
    key = fingerprint(inputs, specs)
    with closing(physical.connect()) as db, db:
        db.execute(SCHEMA)
        recorded_at = physical.clock()
        if not known_at <= recorded_at < week_end + WEEK:
            raise ValueError("El cierre ya no está vigente al registrar la propuesta.")
        inserted = db.execute(
            "INSERT OR IGNORE INTO strategic_proposals VALUES(?,?,?,?,?,?,?)",
            (
                key,
                int(week_end),
                known_at,
                recorded_at,
                week_end + WEEK,
                canonical(inputs),
                canonical(specs),
            ),
        ).rowcount
        if not inserted:
            original = db.execute(
                "SELECT input_hash FROM strategic_proposals WHERE week_end=?",
                (week_end,),
            ).fetchone()
            if not original or original[0] != key:
                raise ValueError(
                    "Ya existe una propuesta para este cierre con otros datos iniciales."
                )
    if inserted and physical.enabled:
        physical.event.set()
    return status(physical, key)


def pending_offer(db, now):
    row = db.execute(
        """SELECT p.* FROM strategic_proposals p
           WHERE p.recorded_at<=? AND p.expires>? AND NOT EXISTS
           (SELECT 1 FROM jobs j WHERE j.input_hash=p.input_hash AND
            (j.status!='budget_limit' OR j.job_id IS NOT NULL OR j.created>?))
           ORDER BY p.week_end LIMIT 1""",
        (now, now, now - 300),
    ).fetchone()
    if row:
        try:
            specs = json.loads(row["specs"])
            if fingerprint(json.loads(row["inputs"]), specs) == row["input_hash"]:
                return (row["input_hash"], row["expires"], specs, now, False)
        except ValueError, TypeError:
            pass
    return None


def weekly_priority(db, key):
    """A provider-acknowledged intraday submission can defer this weekly offer once."""
    row = db.execute(
        f"""SELECT p.recorded_at, EXISTS(
               SELECT 1 FROM jobs WHERE created>=p.recorded_at AND job_id IS NOT NULL
               AND {INTRADAY}
           ) FROM strategic_proposals p WHERE p.input_hash=?""",
        (key,),
    ).fetchone()
    return row[0], bool(row[1])


def status(physical, key, now=None):
    """Return a receipt known by this timestamp; only verified, fresh counts give weights."""
    now = physical.clock() if now is None else now
    if (
        type(now) not in (int, float)
        or not math.isfinite(now)
        or now > physical.clock()
    ):
        raise ValueError("Se requiere un instante observado, hasta la hora actual.")
    with closing(physical.connect()) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='strategic_proposals'"
        ).fetchone():
            return None
        p = db.execute(
            "SELECT * FROM strategic_proposals WHERE input_hash=? AND recorded_at<=?",
            (key, now),
        ).fetchone()
        if not p:
            return None
        job = None
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone():
            job = db.execute(
                "SELECT * FROM jobs WHERE input_hash=? AND created<=?", (key, now)
            ).fetchone()

    out = {
        "input_hash": key,
        "model": VERSION,
        "week_end": p["week_end"],
        "known_at": p["known_at"],
        "recorded_at": p["recorded_at"],
        "expires_at": p["expires"],
        "profile": physical.profile,
        "weights": None,
        "fallback_weights": None,
        "classical_weights": None,
        "committee_weights": None,
        "job_id": None,
        "backend": None,
        "received_at": None,
        "finished_at": None,
        "shots": None,
        "counts": None,
        "quality": None,
        "differs_from_classical": None,
        "differs_from_committee": None,
    }
    try:
        inputs, specs = json.loads(p["inputs"]), json.loads(p["specs"])
        intact = fingerprint(inputs, specs) == key
    except ValueError, TypeError:
        intact = False
    if (
        not intact
        or inputs["week_end"] != p["week_end"]
        or p["expires"] != p["week_end"] + WEEK
        or not p["week_end"] <= p["known_at"] <= p["recorded_at"] <= now
    ):
        return dict(out, status="invalid_evidence")
    problem = inputs["problem"]
    out.update(
        source=inputs["source"],
        assets=list(ASSETS),
        classical_weights=problem["exact_weights"],
        classical_state=problem["exact_state"],
        committee_weights=problem["targets"],
    )
    fresh = now < p["expires"]
    if fresh and physical.profile == "committee_async_qpu":
        out["fallback_weights"] = problem["targets"]
    if not job:
        return dict(
            out,
            status=("queued" if physical.enabled else "unconfigured")
            if fresh
            else "expired",
        )
    try:
        same_circuit = json.loads(job["specs"]) == specs
    except ValueError, TypeError:
        same_circuit = False
    if (
        not same_circuit
        or job["expires"] != p["expires"]
        or job["created"] < p["recorded_at"]
    ):
        return dict(out, status="invalid_evidence")
    out.update(job_id=job["job_id"], backend=job["backend"])
    received = job["completed"]
    if received is None or received > now:
        visible = "pending" if received is not None else job["status"]
        return dict(out, status=visible if fresh else "expired")
    out.update(received_at=received, finished_at=job["provider_finished"])
    if job["status"] not in ("completed", "expired"):
        return dict(out, status=job["status"] if fresh else "expired")
    try:
        end = datetime.fromisoformat(job["provider_finished"])
        if end.tzinfo is None or not job["created"] <= end.timestamp() <= received:
            raise ValueError("provider timestamp outside observed interval")
        observed = json.loads(job["counts"])
        if (
            not job["job_id"]
            or not job["backend"]
            or set(observed) != {SYMBOL}
            or not job["created"] <= received
        ):
            raise ValueError("incomplete job identity/counts")
    except TypeError, KeyError, ValueError:
        return dict(out, status="invalid_evidence")
    counts = observed[SYMBOL]
    spec = specs[SYMBOL]
    quality = evaluate_readout(
        spec["energies"],
        spec["probabilities"],
        counts,
        SHOTS,
        batch_assets=1,
        state_indices=True,
    )
    valid = quality["reason"] != "invalid_readout"
    out.update(counts=counts, shots=SHOTS if valid else None, quality=quality)
    if not fresh or received >= p["expires"]:
        return dict(out, status="expired")
    state = quality.get("state")
    if (
        state is None
        or not problem["feasible"][state]
        or state != problem["exact_state"]
    ):
        return dict(out, status="inconclusive" if valid else "invalid_evidence")
    if physical.profile == "local_research":
        return dict(out, status="physical_disabled")
    weights = problem["weights_by_state"][state]
    return dict(
        out,
        status="accepted",
        weights=weights,
        fallback_weights=None,
        differs_from_classical=weights != problem["exact_weights"],
        differs_from_committee=weights != problem["targets"],
    )
