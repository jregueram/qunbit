"""Chronological logistic SGD on next-observation EUR/CHF direction."""

import math
import sqlite3
from contextlib import closing, contextmanager
from datetime import date
from pathlib import Path


_SCHEMA = """
CREATE TABLE IF NOT EXISTS lab_model (
    version INTEGER PRIMARY KEY, parent INTEGER, bias REAL NOT NULL, weight REAL NOT NULL,
    reason TEXT NOT NULL, restored_from INTEGER
);
INSERT OR IGNORE INTO lab_model VALUES (0,NULL,0.0,0.0,'initial',NULL);
CREATE TABLE IF NOT EXISTS lab_observation (
    day TEXT PRIMARY KEY, price REAL NOT NULL CHECK(price>0), feature REAL NOT NULL,
    prediction REAL NOT NULL, version INTEGER NOT NULL REFERENCES lab_model(version),
    label INTEGER, observed_on TEXT, brier REAL
);
"""


def _probability(bias, weight, feature):
    logit = max(-40.0, min(40.0, bias + weight * feature))
    return 1.0 / (1.0 + math.exp(-logit))


class OnlineModel:
    """One stream per database. Dates are end-of-day availability in this replay."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _active(db):
        return db.execute(
            "SELECT * FROM lab_model ORDER BY version DESC LIMIT 1"
        ).fetchone()

    def observe_many(self, rows):
        """A retry of an identical observation is a no-op. Refuse historical edits."""
        with self._transaction() as db:
            for day, price in rows:
                date_value = date.fromisoformat(day)
                if (
                    day != date_value.isoformat()
                    or not math.isfinite(price)
                    or price <= 0
                ):
                    raise ValueError("Fecha o precio de referencia inválido")
                seen = db.execute(
                    "SELECT price FROM lab_observation WHERE day=?", (day,)
                ).fetchone()
                if seen:
                    if seen["price"] != price:
                        raise ValueError("Observación existente con precio diferente")
                    continue
                previous = db.execute(
                    "SELECT * FROM lab_observation ORDER BY day DESC LIMIT 1"
                ).fetchone()
                model = self._active(db)
                feature = 0.0
                version = model["version"]
                bias, weight = model["bias"], model["weight"]
                if previous:
                    if day <= previous["day"]:
                        raise ValueError("Observación fuera de orden")
                    label = int(price > previous["price"])
                    published_score = (previous["prediction"] - label) ** 2
                    db.execute(
                        "UPDATE lab_observation SET label=?,observed_on=?,brier=? WHERE day=?",
                        (label, day, published_score, previous["day"]),
                    )
                    residual = label - _probability(bias, weight, previous["feature"])
                    bias += 0.05 * residual
                    weight += 0.05 * residual * previous["feature"]
                    version += 1
                    db.execute(
                        "INSERT INTO lab_model VALUES (?,?,?,?,?,NULL)",
                        (version, model["version"], bias, weight, "observation:" + day),
                    )
                    feature = max(
                        -3.0, min(3.0, 100.0 * (price / previous["price"] - 1))
                    )
                db.execute(
                    "INSERT INTO lab_observation(day,price,feature,prediction,version) VALUES(?,?,?,?,?)",
                    (day, price, feature, _probability(bias, weight, feature), version),
                )
        return self.report()

    def rollback(self, version):
        """Copy weights as a new version. Preserve prior predictions and labels."""
        with self._transaction() as db:
            target = db.execute(
                "SELECT * FROM lab_model WHERE version=?", (version,)
            ).fetchone()
            if target is None:
                raise ValueError("Versión de modelo desconocida")
            parent = self._active(db)["version"]
            db.execute(
                "INSERT INTO lab_model VALUES(?,?,?,?,?,?)",
                (
                    parent + 1,
                    parent,
                    target["bias"],
                    target["weight"],
                    "rollback",
                    version,
                ),
            )
        return self.report()

    def report(self):
        with self._transaction() as db:
            model = dict(self._active(db))
            summary = dict(
                db.execute("""SELECT count(*) observations, count(label) scored,
                avg(brier) mean_brier, max(day) last_observation FROM lab_observation""").fetchone()
            )
            pending = db.execute("""SELECT day,version,prediction FROM lab_observation
                                    WHERE label IS NULL ORDER BY day DESC LIMIT 1""").fetchone()
        return {
            **summary,
            "active_model": model,
            "pending": dict(pending) if pending else None,
            "target": "próxima referencia superior",
            "neutral_brier": 0.25,
            "status": "candidato experimental",
            "engine": "regresión logística SGD local v1",
        }
