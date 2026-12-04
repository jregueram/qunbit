"""Cola SQLite de investigación offline. Una invocación work atiende como máximo un trabajo."""

import argparse
from contextlib import closing, contextmanager
import json
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[1]
KINDS = ("margin", "route", "strategy", "quantum")
LEASE_SECONDS = 60
MAX_RUNTIME = 30


def _dump(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )


def _payload(kind, payload):
    if kind not in KINDS or not isinstance(payload, dict):
        raise ValueError("Tipo de trabajo o parámetros inválidos")
    if kind == "strategy":
        from strategies.designer import compile_rule

        if set(payload) != {"rule"}:
            raise ValueError("Se requiere una sola regla")
        return {"rule": compile_rule(payload["rule"])}
    if payload:
        raise ValueError("Este laboratorio no admite parámetros")
    return {}


def _calculate(kind, payload):
    args = _payload(kind, payload)
    if kind == "margin":
        from digital_twin.margin import demo

        return demo()
    if kind == "route":
        from shadow_trading.study import demo

        return demo()
    if kind == "quantum":
        from engines.quantum.tournament import tournament

        return tournament()
    from strategies.designer import study

    return study(args["rule"])


class JobQueue:
    def __init__(self, path, *, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, ttl INTEGER NOT NULL,
                max_attempts INTEGER NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, available REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, token TEXT, lease_until REAL,
                result TEXT, error TEXT, finished REAL)""")

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _view(row):
        data = dict(row)
        data.pop("token")
        data["payload"] = json.loads(data["payload"])
        data["result"] = json.loads(data["result"]) if data["result"] else None
        data["budget_chf"] = 0
        return data

    @staticmethod
    def _expire(db, now):
        db.execute(
            """UPDATE jobs SET status='expired',token=NULL,lease_until=NULL,finished=?,error='ttl_elapsed'
                      WHERE status IN ('queued','running') AND expires<=?""",
            (now, now),
        )
        db.execute(
            """UPDATE jobs SET status='failed',token=NULL,lease_until=NULL,finished=?,error='attempts_exhausted'
                      WHERE status='running' AND lease_until<=? AND attempts>=max_attempts""",
            (now, now),
        )
        db.execute(
            """UPDATE jobs SET status='queued',token=NULL,lease_until=NULL,available=?,error='worker_lease_expired'
                      WHERE status='running' AND lease_until<=?""",
            (now, now),
        )

    def enqueue(self, key, kind, payload, *, ttl=86400, max_attempts=3, budget_chf=0):
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,96}", key):
            raise ValueError("Identificador inválido")
        if type(budget_chf) is not int or budget_chf != 0:
            raise ValueError("Presupuesto externo permitido: 0 CHF")
        if (
            type(ttl) is not int
            or not 1 <= ttl <= 30 * 86400
            or type(max_attempts) is not int
            or not 1 <= max_attempts <= 5
        ):
            raise ValueError("TTL o intentos fuera de presupuesto")
        spec = _dump(_payload(kind, payload))
        with self._transaction() as db:
            now = self.clock()
            self._expire(db, now)
            existing = db.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()
            if existing:
                if (kind, spec, ttl, max_attempts) != tuple(
                    existing[f] for f in ("kind", "payload", "ttl", "max_attempts")
                ):
                    raise ValueError("Conflicto de idempotencia")
            else:
                db.execute(
                    """INSERT INTO jobs(id,kind,payload,ttl,max_attempts,created,expires,available,status)
                              VALUES(?,?,?,?,?,?,?,?,'queued')""",
                    (key, kind, spec, ttl, max_attempts, now, now + ttl, now),
                )
            return self._view(
                db.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()
            )

    def claim(self):
        with self._transaction() as db:
            now = self.clock()
            self._expire(db, now)
            # One lease at a time limits aggregate local compute even when CLI workers race.
            if db.execute(
                "SELECT 1 FROM jobs WHERE status='running' LIMIT 1"
            ).fetchone():
                return None
            row = db.execute(
                """SELECT * FROM jobs WHERE status='queued' AND available<=?
                                ORDER BY created,id LIMIT 1""",
                (now,),
            ).fetchone()
            if not row:
                return None
            token = secrets.token_hex(24)
            until = min(row["expires"], now + LEASE_SECONDS)
            db.execute(
                """UPDATE jobs SET status='running',attempts=attempts+1,token=?,lease_until=?
                          WHERE id=?""",
                (token, until, row["id"]),
            )
            return {
                "id": row["id"],
                "kind": row["kind"],
                "payload": json.loads(row["payload"]),
                "token": token,
                "lease_until": until,
            }

    def finish(self, claim, *, result=None, error=None):
        if (result is None) == (error is None):
            raise ValueError("Indique un resultado o un error")
        with self._transaction() as db:
            now = self.clock()
            self._expire(db, now)
            row = db.execute(
                "SELECT * FROM jobs WHERE id=? AND token=? AND status='running'",
                (claim["id"], claim["token"]),
            ).fetchone()
            if not row:
                return False
            if error is None:
                db.execute(
                    "UPDATE jobs SET status='done',result=?,error=NULL,finished=? WHERE id=?",
                    (_dump(result), now, row["id"]),
                )
            elif row["attempts"] >= row["max_attempts"]:
                db.execute(
                    "UPDATE jobs SET status='failed',error=?,finished=? WHERE id=?",
                    (str(error)[:100], now, row["id"]),
                )
            else:
                db.execute(
                    "UPDATE jobs SET status='queued',error=?,available=? WHERE id=?",
                    (str(error)[:100], now + 2 ** (row["attempts"] - 1), row["id"]),
                )
            db.execute(
                "UPDATE jobs SET token=NULL,lease_until=NULL WHERE id=?", (row["id"],)
            )
            return True

    def work(self):
        claim = self.claim()
        if not claim:
            return {"status": "idle"}
        # Fixed Python entry point, limited wall time and fixed registry of read-only calculations.
        timeout = min(MAX_RUNTIME, claim["lease_until"] - self.clock())
        try:
            if timeout <= 0:
                raise TimeoutError("lease expired")
            proc = subprocess.run(
                [sys.executable, "-m", "infrastructure.jobs", "_calculate"],
                cwd=ROOT,
                input=_dump([claim["kind"], claim["payload"]]),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout,
                check=True,
            )
            accepted = self.finish(claim, result=json.loads(proc.stdout))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            accepted = self.finish(claim, error=type(exc).__name__)
        return {
            "id": claim["id"],
            "accepted": accepted,
            "status": self.get(claim["id"])["status"],
        }

    def get(self, key):
        with self._transaction() as db:
            self._expire(db, self.clock())
            row = db.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()
            if not row:
                raise ValueError("Trabajo desconocido")
            return self._view(row)


def main():
    if sys.argv[1:] == ["_calculate"]:
        kind, payload = json.loads(sys.stdin.read(4096))
        print(_dump(_calculate(kind, payload)))
        return
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db", default="data/jobs/research.sqlite3")
    commands = cli.add_subparsers(dest="action", required=True)
    add = commands.add_parser("enqueue")
    add.add_argument("id")
    add.add_argument("kind", choices=KINDS)
    add.add_argument("--rule")
    add.add_argument("--ttl", type=int, default=86400)
    add.add_argument("--attempts", type=int, default=3)
    commands.add_parser("work")
    commands.add_parser("status").add_argument("id")
    args = cli.parse_args()
    queue = JobQueue(args.db)
    if args.action == "enqueue":
        result = queue.enqueue(
            args.id,
            args.kind,
            {"rule": args.rule} if args.rule is not None else {},
            ttl=args.ttl,
            max_attempts=args.attempts,
        )
    elif args.action == "work":
        result = queue.work()
    else:
        result = queue.get(args.id)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
