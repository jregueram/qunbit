
"""Persistent cooperative compute queue for Qunbit."""

import json
import sqlite3
import time
import secrets
import hmac
from pathlib import Path
from contextlib import closing

PRIORITIES = {
    "chat": 80,
    "analysis": 60,
    "mathematics": 50,
    "embedding": 40,
    "quantum_simulation": 30,
    "learning": 20,
    "public_news_overlap_v1": 10,
    "public_history_5m_v1": 9,
    "public_return_summary_v1": 10,
    "public_direction_5m_v1": 11,
    "public_quant_grid_v1": 12,
    "public_risk_lab_v1": 8
}

FILE = "compute-queue.sqlite3"

def connect(directory):
    db = sqlite3.connect(
        Path(directory) / FILE,
        timeout=5
    )

    db.row_factory = sqlite3.Row

    db.execute("""
        CREATE TABLE IF NOT EXISTS jobs(
            id TEXT PRIMARY KEY,
            owner TEXT NOT NULL,
            kind TEXT NOT NULL,
            priority INTEGER NOT NULL,
            payload TEXT NOT NULL,
            state TEXT NOT NULL,
            created REAL NOT NULL,
            expires REAL NOT NULL,
            worker TEXT,
            token TEXT,
            lease_until REAL,
            attempts INTEGER NOT NULL DEFAULT 0,
            result TEXT,
            finished REAL
        )
    """)

    db.execute("""
        CREATE INDEX IF NOT EXISTS job_priority
        ON jobs(owner,state,priority,created)
    """)

    db.execute("""CREATE INDEX IF NOT EXISTS work_receipts_by_device
        ON jobs(owner,kind,worker,finished DESC,id DESC) WHERE state='completed'""")
    db.execute("""CREATE INDEX IF NOT EXISTS pending_job_expiry ON jobs(expires)
        WHERE state IN ('queued','running')""")
    db.execute("""CREATE INDEX IF NOT EXISTS pending_job_lease ON jobs(lease_until)
        WHERE state='running'""")
    db.execute("""CREATE INDEX IF NOT EXISTS dedicated_results ON jobs(owner,finished,id)
        WHERE state='completed' AND worker GLOB 'volunteer-dedicated-*'""")
    db.execute("""CREATE INDEX IF NOT EXISTS recent_public_work ON jobs(owner,kind,state,finished DESC)""")
    db.commit()

    return db

def submit(directory, owner, kind, payload, ttl=3600, *, job_id=None):
    with closing(connect(directory)) as db, db:
        return enqueue(db,owner,kind,payload,ttl,job_id=job_id)


def enqueue(db, owner, kind, payload, ttl=3600, *, job_id=None):

    if kind not in PRIORITIES:
        raise ValueError("Unsupported job type")

    if not owner or not 1 <= ttl <= 86400:
        raise ValueError("Invalid job parameters")

    encoded = json.dumps(
        payload, ensure_ascii=False, allow_nan=False
    )

    if len(encoded) > 16000:
        raise ValueError("Payload too large")

    now = time.time()
    job = job_id or secrets.token_hex(16)

    db.execute("""
        INSERT OR IGNORE INTO jobs(
            id,owner,kind,priority,payload,
            state,created,expires
        ) VALUES(?,?,?,?,?,'queued',?,?)
    """, (
        job, owner, kind, PRIORITIES[kind],
        encoded, now, now+ttl
    ))
    if job_id is not None:
        existing = db.execute("SELECT owner,kind,payload FROM jobs WHERE id=?", (job,)).fetchone()
        if tuple(existing) != (owner, kind, encoded):
            raise ValueError("Job identifier already in use")

    return job

def recover(db, now):

    db.execute("""
        UPDATE jobs
        SET state='expired', finished=?
        WHERE state IN ('queued','running')
        AND expires<=?
    """, (now, now))

    db.execute("""
        UPDATE jobs
        SET state='failed', finished=?
        WHERE state='running'
        AND lease_until<=?
        AND attempts>=3
    """, (now, now))

    db.execute("""
        UPDATE jobs
        SET state='queued',worker=NULL,
            token=NULL,lease_until=NULL
        WHERE state='running'
        AND lease_until<=?
        AND expires>?
        AND attempts<3
    """, (now, now))

def claim(directory, owner, worker,
          capabilities, lease=600, *, min_age=0, max_age=None, admit=None, resume=False, exclusive_worker=False, admit_window=None,
          lease_by_kind=None):

    allowed = sorted(
        set(capabilities) & set(PRIORITIES)
    )

    if not allowed or not owner or not worker:
        return None

    if not 1 <= lease <= 1800:
        raise ValueError("Invalid lease")

    now = time.time()
    marks = ",".join("?" for _ in allowed)

    with closing(connect(directory)) as db, db:

        db.execute("BEGIN IMMEDIATE")

        recover(db, now)

        if resume or exclusive_worker:
            current = db.execute("""SELECT * FROM jobs WHERE owner=? AND worker=? AND state='running'
                ORDER BY created,id LIMIT 1""", (owner,worker)).fetchone()
            if current is not None:
                if not resume or current["kind"] not in allowed:
                    return None
                payload = json.loads(current["payload"])
                if admit and not admit(current["kind"], payload):
                    return None
                return dict(id=current["id"], kind=current["kind"], payload=payload,
                            token=current["token"], expires=min(current["lease_until"], current["expires"]))
        limit = "" if admit or admit_window else "LIMIT 1"
        candidates = db.execute(f"""
            SELECT * FROM jobs
            WHERE owner=? AND state='queued'
            AND kind IN ({marks})
            AND expires>? AND created<=? AND (? IS NULL OR created>?)
            ORDER BY priority DESC,created,id
            {limit}
        """, (owner, *allowed, now, now-min_age, max_age,
              now-max_age if max_age is not None else None))
        row = next((candidate for candidate in candidates
                    if (admit_window is None or admit_window(candidate["kind"], candidate["created"],
                                                               candidate["expires"], now))
                    and (admit is None or admit(candidate["kind"], json.loads(candidate["payload"])))), None)

        if row is None:
            return None

        token = secrets.token_hex(32)
        duration = (lease_by_kind or {}).get(row["kind"], lease)
        if not 1 <= duration <= 1800:
            raise ValueError("Invalid job lease")
        until = min(row["expires"], now + duration)

        db.execute("""
            UPDATE jobs
            SET state='running', worker=?,
                token=?, lease_until=?,
                attempts=attempts+1
            WHERE id=?
        """, (worker, token, until, row["id"]))

        return {
            "id": row["id"],
            "kind": row["kind"],
            "payload": json.loads(row["payload"]),
            "token": token,
            "expires": until
        }

def complete(directory, owner, worker,
             job, token, result, *, validate=None):

    encoded = json.dumps(
        result, ensure_ascii=False, allow_nan=False
    )

    if len(encoded) > 32000:
        raise ValueError("Result too large")

    now = time.time()

    with closing(connect(directory)) as db, db:

        db.execute("BEGIN IMMEDIATE")

        row = db.execute("""
            SELECT * FROM jobs
            WHERE id=? AND owner=? AND worker=?
            AND state IN ('running','completed')
        """, (job, owner, worker)).fetchone()

        if not row or not isinstance(token, str):
            return False

        if not hmac.compare_digest(
            row["token"], token
        ):
            return False

        if validate is not None and not validate(row["kind"], json.loads(row["payload"]), result):
            return False
        if row["state"] == "completed":
            return json.loads(row["result"]) == result
        if now >= min(
            row["expires"], row["lease_until"]
        ):
            return False

        db.execute("""
            UPDATE jobs
            SET state='completed',
                result=?,finished=?
            WHERE id=?
        """, (encoded, now, job))

        return True

def status(directory, owner):

    with closing(connect(directory)) as db:

        return [
            dict(row)
            for row in db.execute("""
                SELECT kind,state,count(*) AS total
                FROM jobs WHERE owner=?
                GROUP BY kind,state
            """, (owner,))
        ]