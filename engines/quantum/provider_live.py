"""Causal receipts from gate-based physical providers for the shared paper opportunity."""

from itertools import permutations
import json
import sqlite3
from contextlib import closing
from uuid import UUID

from engines.quantum.belenos_live import FILE
from engines.quantum.decision_quality import evaluate_readout
from engines.quantum.ibm_provider import SHOTS
from engines.quantum.physical import digest

IQM = "IQM Resonance"
OPEN = "Open Quantum"
from engines.quantum import quafu_sqc

QUAFU = quafu_sqc.PROVIDER
PROVIDERS = (IQM, OPEN, QUAFU)


def shots_for(provider):
    return quafu_sqc.SHOTS if provider == QUAFU else SHOTS


def job_ok(provider, job):
    return quafu_sqc.valid_job(job) if provider == QUAFU else uuid_ok(job)


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS provider_submissions(
          provider TEXT NOT NULL,input_hash TEXT NOT NULL,started REAL NOT NULL,state TEXT NOT NULL,
          job_id TEXT,backend TEXT,detail TEXT,PRIMARY KEY(provider,input_hash),UNIQUE(provider,job_id));
        CREATE TABLE IF NOT EXISTS provider_results(
          provider TEXT NOT NULL,input_hash TEXT NOT NULL,instrument TEXT NOT NULL,side TEXT NOT NULL,
          expires REAL NOT NULL,received REAL NOT NULL,job_id TEXT NOT NULL,backend TEXT NOT NULL,
          counts TEXT NOT NULL,quality TEXT NOT NULL,PRIMARY KEY(provider,input_hash),UNIQUE(provider,job_id));
        CREATE TABLE IF NOT EXISTS provider_groups(
          input_hash TEXT PRIMARY KEY, selected REAL NOT NULL, expires REAL NOT NULL,
          iqm_backend TEXT NOT NULL, open_backend TEXT NOT NULL);
    """)


def uuid_ok(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def physical_backend(provider, backend):
    if provider == QUAFU:
        return backend in quafu_sqc.CHIPS
    if provider == IQM:
        from engines.quantum.iqm_free import PHYSICAL

        return backend in PHYSICAL
    return provider == OPEN and uuid_ok(backend)


def quality(spec, counts, *, batch_assets=1, provider=None):
    def evaluate(histogram):
        return evaluate_readout(
            spec["energies"],
            spec["probabilities"],
            histogram,
            shots_for(provider),
            targets=spec["targets_pct"], model_version=spec.get("model_version"),
            batch_assets=batch_assets,
        )

    checked = evaluate(counts)
    if provider != QUAFU or not checked["accepted"]:
        return checked
    if not quafu_sqc.raw_counts(counts):
        return dict(checked, accepted=False, reason="invalid_readout", target_pct=None)
    # SQC reports a physical-wire histogram whose ordering is not authenticated.
    # An actionable result must survive every assignment of the three readouts.
    for order in permutations(range(3)):
        mapped = {
            "".join(bits[i] for i in order): count for bits, count in counts.items()
        }
        if mapped == counts:
            continue
        alternate = evaluate(mapped)
        if (
            not alternate["accepted"]
            or alternate["target_pct"] != checked["target_pct"]
        ):
            return dict(
                checked,
                accepted=False,
                reason="ambiguous_readout_order",
                target_pct=None,
            )
    return checked


def readonly(directory):
    return sqlite3.connect(
        (directory / FILE).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1
    )


def applicable(directory, opportunity, instrument, side, now):
    if not opportunity or side not in ("buy", "sell"):
        return []
    key, expires, spec = opportunity
    if not now < expires or digest([instrument, side, spec]) != key:
        return []
    accepted = []
    try:
        with closing(readonly(directory)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                """SELECT r.*,o.spec FROM provider_results r
              JOIN provider_submissions s USING(provider,input_hash)
              JOIN opportunities o USING(input_hash)
              WHERE r.input_hash=? AND r.instrument=? AND r.side=? AND r.expires=?
              AND r.instrument=o.instrument AND r.side=o.side AND r.expires=o.expires
              AND r.job_id=s.job_id AND r.backend=s.backend AND s.state='completed'
              AND o.created<=s.started AND s.started<=r.received AND r.received<=? AND ?<r.expires""",
                (key, instrument, side, expires, now, now),
            ).fetchall()
        for row in rows:
            if (
                not job_ok(row["provider"], row["job_id"])
                or not physical_backend(row["provider"], row["backend"])
                or digest([instrument, side, json.loads(row["spec"])]) != key
            ):
                continue
            checked = quality(spec, json.loads(row["counts"]), provider=row["provider"])
            if checked["accepted"]:
                accepted.append(
                    {
                        "provider": row["provider"],
                        "backend": row["backend"],
                        "job_id": row["job_id"],
                        "input_hash": key,
                        "instrument": instrument,
                        "side": side,
                        "received": row["received"],
                        "expires": expires,
                        "detections": shots_for(row["provider"]),
                        "target_pct": checked["target_pct"],
                    }
                )
    except sqlite3.Error, ValueError, TypeError, KeyError:
        return []
    return accepted


def active_markets(directory, now):
    try:
        with closing(readonly(directory)) as db:
            return [
                r[0]
                for r in db.execute(
                    """SELECT DISTINCT instrument FROM provider_results
                WHERE received<=? AND expires>? AND instr(instrument,':')>0
                AND json_extract(quality,'$.accepted')=1 ORDER BY received DESC LIMIT 8""",
                    (now, now),
                )
            ]
    except sqlite3.Error:
        return []


def requires_all(directory):
    try:
        policy = json.loads((directory / "quantum-policy.json").read_bytes())
        return policy.get("decision_quorum") == "all_four"
    except FileNotFoundError:
        return False
    except OSError, ValueError, TypeError:
        return True
