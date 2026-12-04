"""Bind a live Belenos measurement to a paper decision and its same-cycle control."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from engines.quantum.belenos_live import FILE, publish_opportunity
from engines.quantum.physical import digest
from paper_trading.v2_market import BAR_SECONDS

SCHEMA = """CREATE TABLE IF NOT EXISTS belenos_decisions(
    job_id TEXT NOT NULL, instrument TEXT NOT NULL, side TEXT NOT NULL, input_hash TEXT NOT NULL,
    evaluated REAL NOT NULL, expires REAL NOT NULL, before_qty TEXT, after_qty TEXT,
    outcome TEXT NOT NULL, order_id TEXT, PRIMARY KEY(job_id,instrument,side))"""


def opportunity(op, instrument, side, fingerprint, now):
    row = op.get("assets", {}).get(instrument, {})
    if (
        side not in ("buy", "sell")
        or not fingerprint
        or row.get("proposal_hash") != fingerprint
    ):
        return None
    if not row.get("probabilities") or not row.get("last_close_utc"):
        return None
    close = datetime.fromisoformat(row["last_close_utc"]).timestamp()
    expires = close + BAR_SECONDS + 30
    if not close <= now < expires:
        return None
    spec = {
        key: row[key]
        for key in ("energies", "gamma", "beta", "probabilities", "last_close_utc")
    }
    spec.update(
        hash=fingerprint,
        model_version=op["model_version"],
        model_name=op.get("model_name"),
        targets_pct=op["targets_pct"],
    )
    return digest([instrument, side, spec]), expires, spec


def applicable(directory, opportunity, instrument, side, now):
    if not opportunity:
        return None
    key, expires, spec = opportunity
    path = directory / FILE
    if not path.exists():
        return None
    try:
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)
        ) as db:
            row = db.execute(
                """SELECT r.job_id, r.received, r.counts, r.quality, o.spec FROM results r
                JOIN opportunities o USING(input_hash) JOIN submissions s USING(input_hash)
                WHERE r.input_hash=? AND r.backend='qpu:belenos' AND r.instrument=o.instrument
                AND r.side=o.side AND r.expires=o.expires AND r.instrument=? AND r.side=?
                AND r.expires=? AND o.created<=s.started AND s.started<=r.received
                AND s.state='completed' AND r.job_id=s.job_id AND r.received<=? AND ?<r.expires""",
                (key, instrument, side, expires, now, now),
            ).fetchone()
        if row is None:
            return None
        job, received, raw, original_quality, offered_spec = row
        if (
            str(UUID(job)) != job
            or digest([instrument, side, json.loads(offered_spec)]) != key
        ):
            return None
        counts = json.loads(raw)
        from engines.quantum.belenos_live import physical_quality

        quality = physical_quality(
            spec, counts, json.loads(original_quality).get("provider_shots")
        )
        if quality["accepted"]:
            return {
                "job_id": job,
                "instrument": instrument,
                "side": side,
                "input_hash": key,
                "received": received,
                "expires": expires,
                "detections": sum(counts.values()),
                "target_pct": quality["target_pct"],
            }
    except sqlite3.Error, ValueError, KeyError, TypeError, AttributeError:
        return None
    return None


def offer(
    directory, opportunity, instrument, side, now, speculative, edge=0.0, cost=0.0
):
    if not opportunity:
        return
    key, expires, spec = opportunity
    # One offer per closed candle and priority level. Preserve its actual observation time.
    cache_key = (directory, key, speculative)
    if now < _offered.get(cache_key, -float("inf")) + 10:
        return
    try:
        publish_opportunity(
            directory,
            key,
            instrument,
            side,
            now,
            expires,
            spec,
            speculative=speculative,
            edge=edge,
            cost=cost,
        )
    except sqlite3.Error:
        return
    if len(_offered) > 1024:
        _offered.clear()
    _offered[cache_key] = now


_offered = {}


def active_markets(directory, now):
    path = directory / FILE
    if not path.exists():
        return []
    try:
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)
        ) as db:
            return [
                r[0]
                for r in db.execute(
                    """SELECT DISTINCT instrument FROM results
                WHERE backend='qpu:belenos' AND received<=? AND expires>? AND instr(instrument,':')>0
                ORDER BY received DESC LIMIT 8""",
                    (now, now),
                )
            ]
    except sqlite3.Error:
        return []


def record(db, reading, evaluated, before, after, order_id=None):
    if not reading["received"] <= evaluated < reading["expires"]:
        return
    if before is None or after is None or Decimal(after) > Decimal(before):
        outcome = "ejecucion_no_confirmada"
    elif Decimal(before) == Decimal(after):
        outcome = "misma_cantidad"
    elif Decimal(after) == 0:
        outcome = "veto_belenos"
    else:
        outcome = "cantidad_reducida"
    # Preserve the first measured difference over later holds on the same book.
    db.execute(
        """INSERT INTO belenos_decisions VALUES(?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(job_id,instrument,side) DO UPDATE SET evaluated=excluded.evaluated,
        before_qty=excluded.before_qty,after_qty=excluded.after_qty,outcome=excluded.outcome,
        order_id=excluded.order_id WHERE
        (belenos_decisions.outcome='ejecucion_no_confirmada' AND excluded.outcome='misma_cantidad') OR
        (belenos_decisions.outcome IN ('misma_cantidad','ejecucion_no_confirmada')
        AND excluded.outcome IN ('veto_belenos','cantidad_reducida'))""",
        (
            reading["job_id"],
            reading["instrument"],
            reading["side"],
            reading["input_hash"],
            evaluated,
            reading["expires"],
            before,
            after,
            outcome,
            order_id,
        ),
    )
