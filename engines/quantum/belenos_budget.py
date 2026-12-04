"""Reserve time against a verified Explorer allowance before contacting the QPU."""

import hashlib
import json
import math
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from engines.quantum.quandela_cloud import HOST


def _account_seconds(token, start):
    with requests.Session() as session:
        session.trust_env = False
        response = session.get(
            HOST + "/api/tokens/usage/report",
            headers={"Authorization": "Bearer " + token},
            params={"start_time": start.isoformat()},
            allow_redirects=False, timeout=(3, 8),
        )
        if response.status_code != 200:
            raise ValueError("Sin informe de consumo")
        reports = response.json()
    if not isinstance(reports, list) or not reports:
        raise ValueError("Informe incompleto")
    total = 0
    for report in reports:
        jobs = 0
        for item in report["usage"]:
            duration = item["duration_seconds"]
            if (not isinstance(duration, (int, float)) or not math.isfinite(duration)
                    or duration < 0 or item["credits"] != 0):
                raise ValueError("Consumo sin verificar")
            jobs += item["nb_jobs"]
            total += math.ceil(duration)
        if jobs != report["total_jobs"]:
            raise ValueError("Informe parcial")
    return total


def reserve(directory, job_key, max_seconds):
    """Keep ambiguous sends charged locally; never replenish on a calendar change alone."""
    return bool(job_key) and _budget(directory, max_seconds, job_key)


def can_reserve(directory, max_seconds):
    """Read the current allowance without claiming time or creating a ledger."""
    return _budget(directory, max_seconds, None)


def _budget(directory, max_seconds, job_key):
    private = Path(directory) / "qpu-multiproveedor"
    token = os.environ.get("QUNBIT_QUANDELA_TOKEN", "")
    if not token or type(max_seconds) is not int or not 1 <= max_seconds <= 240:
        return False
    now = datetime.now(timezone.utc)
    month = now.strftime("%Y-%m")
    if (now + timedelta(seconds=max_seconds + 60)).month != now.month:
        return False
    try:
        proof = json.loads((private / "belenos-explorer.json").read_bytes())
        if (proof["period"] != month or proof["plan"] != "Explorer"
                or proof["token_sha256"] != hashlib.sha256(token.encode()).hexdigest()):
            return False
        cap = min(600, int(proof["free_seconds"]))
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        used = _account_seconds(token, start)
        # Account usage can lag. Hold every reservation for the entire verified period.
        # The provider previously reported 14 seconds on a ten-second timeout.
        hold = max_seconds + 20
        path = private / "belenos-budget.sqlite3"
        if job_key is None and not path.exists():
            return used + hold + 30 <= cap
        location = path.resolve().as_uri() + ("?mode=ro" if job_key is None else "?mode=rwc")
        with closing(sqlite3.connect(location, uri=True, timeout=5)) as db, db:
            if job_key is not None:
                db.execute("CREATE TABLE IF NOT EXISTS reservations(key TEXT PRIMARY KEY,period TEXT,seconds INTEGER)")
                db.execute("BEGIN IMMEDIATE")
            reserved = db.execute("SELECT COALESCE(SUM(seconds),0) FROM reservations WHERE period=?", (month,)).fetchone()[0]
            if used + reserved + hold + 30 > cap:
                return False
            if job_key is None:
                return True
            return db.execute("INSERT OR IGNORE INTO reservations VALUES(?,?,?)",
                              (job_key, month, hold)).rowcount == 1
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, requests.RequestException):
        return False
