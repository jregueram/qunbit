"""SQLite transactions, tamper-evident audit chain, eight memories and model registry.

The hash chain detects accidental/tampered edits if its trusted head is retained.
It is not a cryptographic signature, external audit, or protection against a DB owner.
JSON only: this module never unpickles an imported model.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import time
from typing import Iterator


MEMORY_KINDS = ("episodic", "semantic", "procedural", "operational", "errors", "neural", "macro", "evolutionary")


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


class Ledger:
    def __init__(self, path: str | Path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as con:
            con.executescript('''
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, previous_hash TEXT NOT NULL, hash TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS memories(id TEXT PRIMARY KEY, kind TEXT NOT NULL, available_at TEXT NOT NULL, payload TEXT NOT NULL, evidence TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS models(id TEXT PRIMARY KEY, family TEXT NOT NULL, payload TEXT NOT NULL, metrics TEXT NOT NULL, parent TEXT, state TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS leases(account TEXT PRIMARY KEY, holder TEXT NOT NULL, token INTEGER NOT NULL, expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS accounts(id TEXT PRIMARY KEY, currency TEXT NOT NULL, initial_cash REAL NOT NULL, cash REAL NOT NULL, peak REAL NOT NULL, day TEXT, day_equity REAL NOT NULL, stopped INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS instruments(symbol TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS positions(account TEXT NOT NULL, symbol TEXT NOT NULL, quantity REAL NOT NULL, average_price REAL NOT NULL, realized_pnl REAL NOT NULL DEFAULT 0, PRIMARY KEY(account,symbol));
            CREATE TABLE IF NOT EXISTS quotes(account TEXT NOT NULL, symbol TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(account,symbol));
            CREATE TABLE IF NOT EXISTS orders(account TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL, filled REAL NOT NULL DEFAULT 0, triggered INTEGER NOT NULL DEFAULT 0, trail REAL, reason TEXT NOT NULL DEFAULT '', PRIMARY KEY(account,id));
            CREATE TABLE IF NOT EXISTS fills(id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL, order_id TEXT NOT NULL, symbol TEXT NOT NULL, at TEXT NOT NULL, side TEXT NOT NULL, quantity REAL NOT NULL, price REAL NOT NULL, commission REAL NOT NULL, realized_pnl REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS account_runtime(account TEXT PRIMARY KEY, observed_at TEXT, configuration TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS financing_periods(account TEXT NOT NULL, at TEXT NOT NULL, start_at TEXT NOT NULL, days REAL NOT NULL, cost REAL NOT NULL, PRIMARY KEY(account,at));
            CREATE INDEX IF NOT EXISTS event_kind ON events(kind,seq);
            CREATE INDEX IF NOT EXISTS fills_account ON fills(account,id);
            CREATE UNIQUE INDEX IF NOT EXISTS one_champion_per_family ON models(family) WHERE state='champion';
            ''')
            # SQL guards protect normal code paths, not a database owner who can
            # drop triggers. The retained audit head remains the external anchor.
            for table in ("events", "memories", "instruments", "fills", "financing_periods"):
                for action in ("UPDATE", "DELETE"):
                    con.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_no_{action.lower()} BEFORE {action} ON {table} BEGIN SELECT RAISE(ABORT, '{table} records are immutable'); END")
            for table, fields in {
                "models": ("id", "family", "payload", "metrics", "parent", "created_at"),
                "orders": ("account", "id", "payload"),
                "account_runtime": ("account", "configuration"),
            }.items():
                changed = " OR ".join(f"NEW.{f} IS NOT OLD.{f}" for f in fields)
                con.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_immutable_fields BEFORE UPDATE ON {table} WHEN {changed} BEGIN SELECT RAISE(ABORT, '{table} identity/content is immutable'); END")
                con.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_no_delete BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT, '{table} records cannot be deleted'); END")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(str(self.path), timeout=10.0)
        try:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("BEGIN IMMEDIATE")
            yield con
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()

    @staticmethod
    def append_in(con, kind: str, payload: dict, at: str | None = None) -> str:
        from .contracts import timestamp
        if not isinstance(kind, str) or not kind.strip() or not isinstance(payload, dict):
            raise ValueError("An event needs a nonempty kind and dictionary payload")
        at = timestamp(at or datetime.now(timezone.utc))
        row = con.execute("SELECT hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        previous = row[0] if row else "0" * 64
        body = canonical(payload)
        digest = hashlib.sha256(canonical([previous, at, kind, body]).encode()).hexdigest()
        con.execute("INSERT INTO events(at,kind,payload,previous_hash,hash) VALUES(?,?,?,?,?)", (at, kind, body, previous, digest))
        return digest

    def append(self, kind: str, payload: dict, at: str | None = None) -> str:
        with self.transaction() as con:
            return self.append_in(con, kind, payload, at)

    def verify(self, trusted_head: str | None = None) -> dict:
        with self.transaction() as con:
            rows = con.execute("SELECT * FROM events ORDER BY seq").fetchall()
        previous = "0" * 64
        for row in rows:
            digest = hashlib.sha256(canonical([previous, row["at"], row["kind"], row["payload"]]).encode()).hexdigest()
            if row["previous_hash"] != previous or row["hash"] != digest:
                return {"valid": False, "first_invalid_seq": row["seq"], "events": len(rows)}
            previous = digest
        return {"valid": trusted_head is None or trusted_head == previous, "events": len(rows), "head": previous, "trusted_head_checked": trusted_head is not None}

    def events(self, kind: str | None = None) -> list[dict]:
        with self.transaction() as con:
            rows = con.execute("SELECT * FROM events WHERE (? IS NULL OR kind=?) ORDER BY seq", (kind, kind)).fetchall()
        return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]

    def remember(self, memory_id: str, kind: str, payload: dict, available_at: str, evidence: list[str] | None = None) -> None:
        from .contracts import timestamp
        if not memory_id or kind not in MEMORY_KINDS:
            raise ValueError("Unknown memory kind")
        at = timestamp(available_at)
        with self.transaction() as con:
            values = (memory_id, kind, at, canonical(payload), canonical(evidence or []))
            old = con.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
            if old:
                if tuple(old) != values:
                    raise ValueError("Memory IDs are immutable; use a new version ID")
                return
            con.execute("INSERT INTO memories VALUES(?,?,?,?,?)", values)
            self.append_in(con, "memory_recorded", {"id": memory_id, "kind": kind}, at)

    def recall(self, kind: str, as_of: str, limit: int = 100) -> list[dict]:
        from .contracts import timestamp
        if kind not in MEMORY_KINDS or not 1 <= limit <= 10000:
            raise ValueError("Invalid memory query")
        with self.transaction() as con:
            rows = con.execute("SELECT * FROM memories WHERE kind=? AND available_at<=? ORDER BY available_at DESC LIMIT ?", (kind, timestamp(as_of), limit)).fetchall()
        return [{**dict(row), "payload": json.loads(row["payload"]), "evidence": json.loads(row["evidence"])} for row in rows]

    def register_model(self, model_id: str, family: str, payload: dict, metrics: dict, parent: str | None = None):
        if not model_id or not family or not isinstance(payload, dict) or not isinstance(metrics, dict):
            raise ValueError("Model id/family and dictionary payload/metrics are required")
        with self.transaction() as con:
            if parent and not con.execute("SELECT id FROM models WHERE id=?", (parent,)).fetchone():
                raise ValueError("Unknown parent model")
            at = datetime.now(timezone.utc).isoformat()
            con.execute("INSERT INTO models VALUES(?,?,?,?,?,?,?)", (model_id, family, canonical(payload), canonical(metrics), parent, "candidate", at))
            self.append_in(con, "model_registered", {"id": model_id, "parent": parent})

    def promote_model(self, model_id: str, minimum_score: float, max_drawdown: float, minimum_samples: int = 30):
        """Fixed gate on out-of-sample metrics. Caller supplies honest evaluation data."""
        if not math.isfinite(minimum_score) or not 0 <= max_drawdown <= 1 or not isinstance(minimum_samples, int) or isinstance(minimum_samples, bool) or minimum_samples < 1:
            raise ValueError("Invalid model promotion gate")
        with self.transaction() as con:
            row = con.execute("SELECT * FROM models WHERE id=?", (model_id,)).fetchone()
            if not row:
                raise ValueError("Unknown model")
            m = json.loads(row["metrics"])
            samples = m.get("samples")
            score, drawdown = m.get("net_score"), m.get("max_drawdown")
            numeric = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            if not isinstance(samples, int) or isinstance(samples, bool) or not numeric(score) or not numeric(drawdown) or not 0 <= drawdown <= 1:
                raise ValueError("Promotion requires finite numeric metrics, a valid drawdown, and integer sample count")
            if m.get("evaluation") != "out_of_sample" or samples < minimum_samples:
                raise ValueError("Out-of-sample evidence with sufficient samples required")
            if score < minimum_score or drawdown > max_drawdown:
                raise ValueError("Candidate failed promotion gate")
            current = con.execute("SELECT * FROM models WHERE family=? AND state='champion'", (row["family"],)).fetchone()
            if current:
                previous_score = json.loads(current["metrics"]).get("net_score")
                if not numeric(previous_score):
                    raise ValueError("Frozen champion has invalid metrics; registry review required")
                if score <= previous_score:
                    raise ValueError("Candidate does not improve the frozen champion")
            con.execute("UPDATE models SET state='retired' WHERE family=? AND state='champion'", (row["family"],))
            con.execute("UPDATE models SET state='champion' WHERE id=?", (model_id,))
            self.append_in(con, "model_promoted", {"id": model_id, "previous": current["id"] if current else None, "gate": {"minimum_score": minimum_score, "max_drawdown": max_drawdown, "minimum_samples": minimum_samples}})

    def rollback_model(self, family: str, model_id: str):
        with self.transaction() as con:
            row = con.execute("SELECT * FROM models WHERE id=? AND family=? AND state='retired'", (model_id, family)).fetchone()
            if not row:
                raise ValueError("Rollback target must be a retired champion in the same family")
            con.execute("UPDATE models SET state='retired' WHERE family=? AND state='champion'", (family,))
            con.execute("UPDATE models SET state='champion' WHERE id=?", (model_id,))
            self.append_in(con, "model_rolled_back", {"family": family, "id": model_id})

    def acquire_lease(self, account: str, holder: str, ttl: float = 60.0, now: float | None = None) -> int:
        now = time.time() if now is None else now
        if not account or not holder or ttl <= 0 or not math.isfinite(ttl) or not math.isfinite(now):
            raise ValueError("Positive lease TTL required")
        with self.transaction() as con:
            old = con.execute("SELECT * FROM leases WHERE account=?", (account,)).fetchone()
            if old and old["expires"] > now and old["holder"] != holder:
                raise RuntimeError("Another execution authority holds the active account lease")
            token = (old["token"] + 1) if old else 1
            con.execute("INSERT INTO leases VALUES(?,?,?,?) ON CONFLICT(account) DO UPDATE SET holder=excluded.holder,token=excluded.token,expires=excluded.expires", (account, holder, token, now + ttl))
            return token

    @staticmethod
    def require_lease(con, account: str, holder: str, token: int, now: float | None = None):
        row = con.execute("SELECT * FROM leases WHERE account=?", (account,)).fetchone()
        current = time.time() if now is None else now
        if not math.isfinite(current):
            raise ValueError("Lease clock must be finite")
        if not row or row["holder"] != holder or row["token"] != token or row["expires"] <= current:
            raise RuntimeError("Execution lease expired or fenced out")

    def release_lease(self, account: str, holder: str, token: int):
        with self.transaction() as con:
            con.execute("UPDATE leases SET expires=0 WHERE account=? AND holder=? AND token=?", (account, holder, token))

    def backup(self, destination: str | Path) -> dict:
        target = Path(destination).resolve()
        if target == self.path or target.exists():
            raise ValueError("Backup destination must be a new file")
        target.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as source, closing(sqlite3.connect(target)) as dest:
            source.backup(dest)
        verification = Ledger(target).verify()
        if not verification["valid"]:
            raise RuntimeError("Backup audit verification failed")
        return {"path": str(target), "sha256": hashlib.sha256(target.read_bytes()).hexdigest(), **verification}

