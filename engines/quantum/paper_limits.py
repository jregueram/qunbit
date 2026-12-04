"""Simultaneous paper exposure constraints and one-provider-at-a-time attribution."""

from decimal import Decimal
from engines.quantum import belenos_decision

QUANDELA = "Quandela Cloud"
REQUIRED_PROVIDERS = ("IBM Quantum", "IQM Resonance", "Open Quantum", QUANDELA)


def strict(engine):
    physical = getattr(getattr(engine, "registry", None), "physical", None)
    return getattr(physical, "cfg", {}).get("decision_quorum") == "all_four"


def quorum(readings, ibm_valid):
    providers = {row["provider"] for row in readings}
    if ibm_valid:
        providers.add("IBM Quantum")
    missing = [provider for provider in REQUIRED_PROVIDERS if provider not in providers]
    return {
        "required": list(REQUIRED_PROVIDERS),
        "received": sorted(providers),
        "missing": missing,
    }


SCHEMA = """CREATE TABLE IF NOT EXISTS provider_qpu_decisions(
    provider TEXT NOT NULL, backend TEXT NOT NULL, job_id TEXT NOT NULL, instrument TEXT NOT NULL,
    side TEXT NOT NULL, input_hash TEXT NOT NULL, evaluated REAL NOT NULL, expires REAL NOT NULL,
    before_qty TEXT, after_qty TEXT, outcome TEXT NOT NULL, order_id TEXT,
    PRIMARY KEY(provider,job_id,instrument,side))"""


def readings(directory, opportunity, instrument, side, now):
    from engines.quantum import provider_live

    if not opportunity:
        return []
    found = list(
        provider_live.applicable(directory, opportunity, instrument, side, now)
    )
    belenos = belenos_decision.applicable(directory, opportunity, instrument, side, now)
    if belenos:
        found.append(dict(belenos, provider=QUANDELA, backend="qpu:belenos"))
    return sorted(found, key=lambda row: row["provider"])


def active_markets(directory, now):
    from engines.quantum import provider_live

    return list(
        dict.fromkeys(
            [
                *provider_live.active_markets(directory, now),
                *belenos_decision.active_markets(directory, now),
            ]
        )
    )


def bound(readings, side):
    targets = [row["target_pct"] for row in readings]
    return (min(targets) if side == "buy" else max(targets)) if targets else None


def compare(readings, side, initial, rescan, admissible):
    """Reuse the same quotes, holdings and independent controls for every arm."""
    scans = {None: initial}

    def at(target):
        if target not in scans:
            scans[target] = rescan(target) if initial["selected"] else initial
        return scans[target]

    factual = at(bound(readings, side))
    before = {}
    evidence = []
    for row in readings:
        target = bound(
            [other for other in readings if other["provider"] != row["provider"]], side
        )
        if target not in before:
            order = at(target)["selected"]
            before[target] = admissible(order) if order else "0"
        evidence.append(dict(row, before_qty=before[target]))
    return factual, evidence


def record(db, reading, at, actual, order_id=None):
    if not reading["received"] <= at < reading["expires"]:
        return
    before = reading["before_qty"]
    if reading["provider"] == QUANDELA:
        belenos_decision.record(db, reading, at, before, actual, order_id)
    if actual is None or before is None or Decimal(actual) > Decimal(before):
        outcome = "ejecucion_no_confirmada"
    elif Decimal(actual) == Decimal(before):
        outcome = "misma_cantidad"
    elif Decimal(actual) == 0:
        outcome = "veto_qpu"
    else:
        outcome = "cantidad_reducida"
    db.execute(
        """INSERT INTO provider_qpu_decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(provider,job_id,instrument,side) DO UPDATE SET evaluated=excluded.evaluated,
        before_qty=excluded.before_qty,after_qty=excluded.after_qty,outcome=excluded.outcome,
        order_id=excluded.order_id WHERE (provider_qpu_decisions.outcome='ejecucion_no_confirmada'
        AND excluded.outcome='misma_cantidad') OR
        (provider_qpu_decisions.outcome IN ('misma_cantidad','ejecucion_no_confirmada')
        AND excluded.outcome IN ('veto_qpu','cantidad_reducida'))""",
        (
            reading["provider"],
            reading["backend"],
            reading["job_id"],
            reading["instrument"],
            reading["side"],
            reading["input_hash"],
            at,
            reading["expires"],
            before,
            actual,
            outcome,
            order_id,
        ),
    )
