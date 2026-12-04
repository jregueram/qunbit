"""On-demand prospective EUR/CHF reference forecast; purposefully disconnected from order execution."""

import argparse
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sqlite3
from urllib.request import Request, urlopen

from scripts.observe_ecb import SOURCE, parse


_SCHEMA = """
CREATE TABLE IF NOT EXISTS captures(id INTEGER PRIMARY KEY, day TEXT NOT NULL, captured_at TEXT NOT NULL,
    price TEXT NOT NULL, source TEXT NOT NULL, sha256 TEXT NOT NULL, csv BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS forecasts(origin TEXT PRIMARY KEY, target TEXT NOT NULL, created_at TEXT NOT NULL,
    source_id INTEGER NOT NULL REFERENCES captures(id), probability REAL NOT NULL, trained_on INTEGER NOT NULL,
    status TEXT NOT NULL, label INTEGER, brier REAL, outcome_id INTEGER REFERENCES captures(id));
"""


def _next_weekday(day):
    day += timedelta(days=1)
    while day.weekday() > 4:
        day += timedelta(days=1)
    return day


def _utc(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Se requiere una hora con zona")
    return value.astimezone(timezone.utc)


class Forward:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(_SCHEMA)

    def capture(self, raw, captured_at, *, clock=lambda: datetime.now(timezone.utc)):
        captured_at = _utc(captured_at)
        if not isinstance(raw, bytes) or len(raw) > 32768:
            raise ValueError("Respuesta inválida o demasiado grande")
        fact = parse(raw, captured_at)
        day, price = date.fromisoformat(fact["day"]), Decimal(fact["chf_per_eur"])
        if day.weekday() > 4:
            raise ValueError("Fecha de referencia fuera de alcance")
        target = _next_weekday(day)
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            created = _utc(clock())
            if created < captured_at:
                raise ValueError("Predicción anterior a la captura")
            latest = db.execute(
                "SELECT * FROM captures ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if latest and (
                captured_at.isoformat() < latest["captured_at"]
                or day.isoformat() < latest["day"]
            ):
                raise ValueError("Captura fuera de orden")
            previous = db.execute(
                "SELECT price FROM captures WHERE day=? ORDER BY id DESC LIMIT 1",
                (day.isoformat(),),
            ).fetchone()
            if previous and Decimal(previous["price"]) == price:
                return "duplicate"
            row = db.execute(
                "INSERT INTO captures(day,captured_at,price,source,sha256,csv) VALUES(?,?,?,?,?,?)",
                (
                    day.isoformat(),
                    captured_at.isoformat(),
                    str(price),
                    SOURCE,
                    hashlib.sha256(raw).hexdigest(),
                    raw,
                ),
            )
            capture_id = row.lastrowid
            if previous:
                # Preserve published probabilities and original score; exclude affected rows from valid statistics.
                db.execute(
                    "UPDATE forecasts SET status='revised' WHERE origin=? OR target=?",
                    (day.isoformat(), day.isoformat()),
                )
                return "revision"
            db.execute(
                "UPDATE forecasts SET status='gap' WHERE status='pending' AND target < ?",
                (day.isoformat(),),
            )
            forecast = db.execute(
                """SELECT f.*,c.price AS baseline FROM forecasts f JOIN captures c ON c.id=f.source_id
                                      WHERE target=? AND status='pending'""",
                (day.isoformat(),),
            ).fetchone()
            if forecast:
                if forecast["created_at"] >= captured_at.isoformat():
                    raise ValueError("La etiqueta debe llegar después de la predicción")
                label = int(price > Decimal(forecast["baseline"]))
                score = (forecast["probability"] - label) ** 2
                db.execute(
                    "UPDATE forecasts SET status='scored',label=?,brier=?,outcome_id=? WHERE origin=?",
                    (label, score, capture_id, forecast["origin"]),
                )
            # Early cutoff avoids estimating today's still-unobserved reference late in the session.
            if created >= datetime.combine(target, time(8), timezone.utc):
                return "reference_only"
            n, up = db.execute(
                "SELECT count(*),coalesce(sum(label),0) FROM forecasts WHERE status='scored'"
            ).fetchone()
            db.execute(
                """INSERT INTO forecasts(origin,target,created_at,source_id,probability,trained_on,status)
                          VALUES(?,?,?,?,?,?,'pending')""",
                (
                    day.isoformat(),
                    target.isoformat(),
                    created.isoformat(),
                    capture_id,
                    (up + 1) / (n + 2),
                    n,
                ),
            )
            return "prediction"

    def status(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            counts = dict(
                db.execute("SELECT status,count(*) FROM forecasts GROUP BY status")
            )
            cap = db.execute(
                "SELECT day,captured_at,price,sha256 FROM captures ORDER BY id DESC LIMIT 1"
            ).fetchone()
            pending = db.execute(
                "SELECT origin,target,created_at,probability,trained_on FROM forecasts WHERE status='pending'"
            ).fetchone()
            brier = db.execute(
                "SELECT avg(brier) FROM forecasts WHERE status='scored'"
            ).fetchone()[0]
            return {
                "source": SOURCE,
                "scope": "predicción prospectiva, referencia informativa BCE",
                "counts": counts,
                "mean_brier": brier,
                "latest_capture": dict(cap) if cap else None,
                "pending": dict(pending) if pending else None,
                "execution": False,
            }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db", type=Path, default=Path("data/forward/references.sqlite3"))
    cli.add_argument("--status", action="store_true", help="Leer resultados locales")
    args = cli.parse_args()
    stream = Forward(args.db)
    if not args.status:
        with urlopen(
            Request(
                SOURCE,
                headers={"Accept": "text/csv", "User-Agent": "invest-ai-research"},
            ),
            timeout=15,
        ) as response:
            raw = response.read(32769)
        stream.capture(raw, datetime.now(timezone.utc))
    print(json.dumps(stream.status(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
