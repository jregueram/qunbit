"""Durable exchange between the paper decision engine and the Belenos observer."""

import json
import sqlite3
from contextlib import closing

FILE = "belenos-live.sqlite3"


def connect(directory):
    db = sqlite3.connect(directory / FILE, timeout=1)
    db.row_factory = sqlite3.Row
    return db


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS opportunities(
            input_hash TEXT PRIMARY KEY, instrument TEXT NOT NULL, side TEXT NOT NULL,
            created REAL NOT NULL, expires REAL NOT NULL, spec TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS opportunities_expires ON opportunities(expires);
        CREATE TABLE IF NOT EXISTS dispatch_cohort(
            slot INTEGER PRIMARY KEY CHECK(slot=1), input_hash TEXT NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS priority(
            input_hash TEXT PRIMARY KEY, speculative INTEGER NOT NULL, margin REAL NOT NULL,
            last_seen REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS submissions(
            input_hash TEXT PRIMARY KEY, started REAL NOT NULL, state TEXT NOT NULL,
            job_id TEXT UNIQUE, detail TEXT);
        CREATE TABLE IF NOT EXISTS results(
            input_hash TEXT PRIMARY KEY, instrument TEXT NOT NULL, side TEXT NOT NULL,
            expires REAL NOT NULL, received REAL NOT NULL, job_id TEXT NOT NULL UNIQUE,
            backend TEXT NOT NULL, counts TEXT NOT NULL, quality TEXT NOT NULL);
    """)


def publish_opportunity(
    directory,
    input_hash,
    instrument,
    side,
    created,
    expires,
    spec,
    *,
    speculative=False,
    edge=0,
    cost=0,
):
    from engines.quantum.physical import digest

    if (
        side not in ("buy", "sell")
        or not created < expires
        or digest([instrument, side, spec]) != input_hash
    ):
        return False
    with closing(connect(directory)) as db, db:
        initialize(db)
        row = db.execute(
            "INSERT OR IGNORE INTO opportunities VALUES(?,?,?,?,?,?)",
            (
                input_hash,
                instrument,
                side,
                created,
                expires,
                json.dumps(spec, allow_nan=False),
            ),
        )
        db.execute(
            """INSERT INTO priority VALUES(?,?,?,?) ON CONFLICT(input_hash) DO UPDATE SET
                   speculative=MIN(priority.speculative,excluded.speculative),margin=excluded.margin,
                   last_seen=excluded.last_seen WHERE excluded.last_seen>=priority.last_seen+10
                   OR excluded.speculative<priority.speculative""",
            (input_hash, int(speculative), abs(float(edge)) - float(cost), created),
        )
        return bool(row.rowcount)


def physical_quality(spec, counts, provider_shots):
    """Bound the physical decision even if undetected photons favour a particular path."""
    from engines.quantum.decision_quality import evaluate_readout
    from engines.quantum.ibm_provider import SHOTS

    valid_counts = isinstance(counts, dict) and all(
        type(n) is int and n >= 0 for n in counts.values()
    )
    detected = sum(counts.values()) if valid_counts else 0
    evidence = {
        "shots": detected,
        "detected": detected,
        "provider_shots": provider_shots,
    }
    if (
        type(provider_shots) is not int
        or provider_shots != SHOTS
        or not 1 <= detected <= SHOTS
    ):
        return dict(evidence, accepted=False, reason="invalid_readout", target_pct=None)

    def evaluate(histogram, n):
        return evaluate_readout(
            spec["energies"],
            spec["probabilities"],
            histogram,
            n,
            targets=spec["targets_pct"], model_version=spec.get("model_version"),
            batch_assets=1,
        )

    quality = evaluate(counts, detected)
    lost = SHOTS - detected
    # The physical distribution conditional on one detected photon is the directly
    # measured quantity. Missing outcomes can also be adversarial: the extrema of
    # TV (convex), expected energy (linear), and the strongest rival's count occur
    # with all missing shots in a single path. Require acceptance at every extreme.
    if lost and quality.get("accepted"):
        bits = (len(spec["energies"]) - 1).bit_length()
        for index in range(len(spec["energies"])):
            label = format(index, f"0{bits}b")
            extreme = counts.copy()
            extreme[label] = extreme.get(label, 0) + lost
            tested = evaluate(extreme, SHOTS)
            if (
                not tested.get("accepted")
                or tested.get("target_pct") != quality["target_pct"]
            ):
                quality.update(
                    accepted=False, reason="loss_sensitive_readout", target_pct=None
                )
                break
    return dict(quality, **evidence, missing=lost)
