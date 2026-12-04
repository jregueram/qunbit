"""Reproduce the offline lab with python -m learning.lab --db path/to/lab.sqlite3."""

import argparse
import csv
import hashlib
import io
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from backtesting.walkforward import evaluate
from engines.quantum.tournament import tournament
from learning.online import OnlineModel
from learning.league import league


SNAPSHOT = (
    Path(__file__).resolve().parents[1] / "research_data" / "ecb_chf_eur_2024_2025.csv"
)
DIGEST = "86d4d7155d87c99e9867e36958bb4320c86ed33e328d94f3907b57acbee08f87"
SOURCE = (
    "https://data-api.ecb.europa.eu/service/data/EXR/D.CHF.EUR.SP00.A"
    "?startPeriod=2024-01-01&endPeriod=2025-12-31&format=csvdata"
)


def snapshot():
    raw = SNAPSHOT.read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(raw).hexdigest() != DIGEST:
        raise ValueError("Huella del conjunto histórico distinta de la registrada")
    return [
        (r["date"], float(r["chf_per_eur"]))
        for r in csv.DictReader(io.StringIO(raw.decode("ascii")))
    ]


def run_lab(path):
    rows = snapshot()
    model = OnlineModel(path)
    learning = model.observe_many(rows)
    experiment = league(rows)
    payload = json.dumps(
        experiment, ensure_ascii=False, sort_keys=True, allow_nan=False
    )
    experiment_id = hashlib.sha256(payload.encode()).hexdigest()
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS lab_experiments
                   (id TEXT PRIMARY KEY, source_sha256 TEXT NOT NULL, payload TEXT NOT NULL)""")
        db.execute(
            "INSERT OR IGNORE INTO lab_experiments VALUES(?,?,?)",
            (experiment_id, DIGEST, payload),
        )
    return {
        "data_kind": "histórico EUR/CHF BCE y QUBO ilustrativo",
        "source": SOURCE,
        "sha256": DIGEST,
        "observations": len(rows),
        "learning": learning,
        "backtest": evaluate(rows),
        "quantum": tournament(),
        "league": {**experiment, "experiment_id": experiment_id},
    }


def main():
    parser = argparse.ArgumentParser(description="Laboratorio local de INVEST AI")
    parser.add_argument("--db", default="runtime/lab.sqlite3")
    parser.add_argument("--restore-model", type=int, metavar="VERSION")
    args = parser.parse_args()
    if args.restore_model is not None:
        result = OnlineModel(args.db).rollback(args.restore_model)
    else:
        result = run_lab(args.db)
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
