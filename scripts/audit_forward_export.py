"""Export only the public ECB reference ledger and validate it before publication."""
import argparse
from contextlib import closing
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
import math
import os
import sqlite3
import tempfile
from urllib.request import urlopen

from paper_trading.forward import _SCHEMA
from scripts.observe_ecb import SOURCE, parse


def public_csv(day):
    day = date.fromisoformat(day).isoformat()
    url = SOURCE.split("?")[0] + f"?startPeriod={day}&endPeriod={day}&format=csvdata"
    with urlopen(url, timeout=20) as response:
        return response.read(32769)


def check_database(db):
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Unresolved foreign key")


def timestamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None or value != parsed.isoformat():
        raise ValueError("Unexpected timestamp")
    return parsed


def export(source, output, verify_public=public_csv):
    output = Path(output).resolve()
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        staged = Path(tmp) / "references.sqlite3"
        uri = Path(source).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as src, closing(sqlite3.connect(staged)) as dst:
            src.execute("BEGIN")
            check_database(src)
            dst.execute("PRAGMA foreign_keys=ON")
            dst.executescript(_SCHEMA)
            captures = {}
            rows = src.execute("SELECT id,day,captured_at,price,source,sha256,csv FROM captures ORDER BY id")
            for row in rows:
                key, day, at, price, url, digest, raw = row
                fact = parse(raw, timestamp(at))
                if (url != SOURCE or len(raw) > 32768 or sha256(raw).hexdigest() != digest
                        or fact["day"] != day or fact["chf_per_eur"] != price or raw != verify_public(day)):
                    raise ValueError("Reference differs from independent public evidence")
                dst.execute("INSERT INTO captures VALUES(?,?,?,?,?,?,?)", row)
                captures[key] = day
            rows = src.execute("SELECT origin,target,created_at,source_id,probability,trained_on,status,label,brier,outcome_id FROM forecasts")
            for row in rows:
                origin, target, at, source_id, probability, trained, status, label, brier, outcome = row
                timestamp(at)
                if (origin != captures[source_id] or target != date.fromisoformat(target).isoformat()
                        or target <= origin or not 0 <= probability <= 1 or type(trained) != int or trained < 0
                        or status not in {"pending", "gap", "revised", "scored"}
                        or (outcome is None and (status == "scored" or label is not None or brier is not None))
                        or (outcome is not None and (captures[outcome] != target or label not in (0, 1)
                            or not math.isclose(brier, (probability-label)**2)))):
                    raise ValueError("Inconsistent forecast")
                dst.execute("INSERT INTO forecasts VALUES(?,?,?,?,?,?,?,?,?,?)", row)
            dst.commit()
            check_database(dst)
        os.link(staged, output)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    export(args.source, args.output)
