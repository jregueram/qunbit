"""Observador de mercado independiente para atribución prospectiva, sin acceso a órdenes."""

import json
import math
import sqlite3
import threading
from contextlib import closing
from datetime import datetime
from decimal import Decimal

from backend.identity import Denied
from paper_trading.entry_fees import describe, entry_reserve
from paper_trading.v2_market import SCALE, Book
from paper_trading.v2_sizing import FEE, MIN_FEE_CENTS, SLIPPAGE

EXIT_GRACE = 60
COOLDOWN = 5
MAX_ATTEMPTS = 2
SCHEMA = """
CREATE TABLE IF NOT EXISTS physical_forward(
 job TEXT NOT NULL,market TEXT NOT NULL,side TEXT NOT NULL,decision_at REAL NOT NULL,
 close_at REAL NOT NULL,facts TEXT NOT NULL,decision_book TEXT NOT NULL,
 entry_at REAL,entry_book TEXT,exit_at REAL,exit_book TEXT,
 entry_tries INTEGER NOT NULL DEFAULT 0,exit_tries INTEGER NOT NULL DEFAULT 0,
 last_try REAL NOT NULL DEFAULT 0,
 PRIMARY KEY(job,market,side),UNIQUE(market,close_at,side)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS forward_due ON physical_forward(close_at);
CREATE TABLE IF NOT EXISTS forward_quote_budget(id INTEGER PRIMARY KEY,last_try REAL NOT NULL);
INSERT OR IGNORE INTO forward_quote_budget VALUES(1,0);
"""


def depth(raw):
    return Book(
        *[Decimal(str(raw[k])) for k in ("bid", "ask", "bid_size", "ask_size")],
        *[float(raw[k]) for k in ("bid_at", "ask_at", "received_at")],
    )


def evidence(key, meta, book, now):
    if meta["market_key"] != key:
        raise ValueError("El libro pertenece a otro mercado")
    native = depth(meta["native_depth"])
    fx = depth(meta["fx_depth"]) if meta.get("fx_depth") else None
    legs = [native, fx] if fx else [native]
    if meta["quote"] != "CHF" and not fx:
        raise ValueError("Falta libro FX")
    if not all(b.current(now) for b in [book, *legs]):
        raise ValueError("Libro caducado")
    return {
        "market_key": key,
        "source": meta["source"],
        "quote": meta["quote"],
        "native_book": native.record(),
        "fx_book": fx.record() if fx else None,
        "book": book.record(),
        "first_received": min(b.received_at for b in legs),
        "captured_at": now,
    }


def positive_size(value):
    n = Decimal(str(value))
    if not n.is_finite() or n < 0 or n * SCALE != (n * SCALE).to_integral():
        raise ValueError("Cantidad sin precisión comprobable")
    return n


def forward_evidence(key, meta, book, when):
    observed = evidence(key, meta, book, when)
    observed["lot_rules"] = {
        field: meta.get(field) for field in
        ("quantity_step", "min_quantity", "min_quote", "catalog_observed_at", "fx_rules")
    }
    return observed


class ForwardStudy:
    def __init__(self, path, clock, quote):
        self.path, self.clock, self.quote = path, clock, quote
        self.stop = threading.Event()
        self.thread = None
        self.last_error = None
        self.calibration = None
        self.weekly_study = None
        self.activity = {"status": "esperando_datos", "scope": "mercados_ampliados"}
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(SCHEMA)

    def record(self, db, facts, sample, when):
        side = facts["side"]
        if (
            not sample
            or not facts["accepted"]
            or not facts["same_input"]
            or side not in ("buy", "sell")
            or facts["outcome"]
            not in ("qpu_objetivo_cero", "ejecutada", "objetivo_fisico_alcanzado")
            or not sample.get("audit_depth")
        ):
            return
        if (
            not datetime.fromisoformat(facts["known_at"]).timestamp()
            <= when
            < datetime.fromisoformat(facts["expires_at"]).timestamp()
        ):
            return
        before = facts.get("quantity_without_qpu")
        after = facts.get("quantity_after_qpu")
        if before is None:
            return
        if after is None and (
            facts["outcome"] == "objetivo_fisico_alcanzado"
            or (
                facts["outcome"] == "qpu_objetivo_cero"
                and side == "buy"
                and facts["target_pct"] == 0
            )
        ):
            after = 0
        if after is None:
            return
        before, after = positive_size(before), positive_size(after)
        if max(before, after) <= 0:
            return
        key = facts["market_key"]
        meta = sample["audit_depth"]
        book = forward_evidence(key, meta, sample["book"], when)
        terms = {
            **facts,
            "quantity_without_qpu": str(before),
            "quantity_with_qpu": str(after),
            "costs": {
                "version": 2,
                "execution_legs": 2 if book["fx_book"] else 1,
                "fee_rate": str(FEE),
                "min_fee_chf": str(Decimal(MIN_FEE_CENTS) / 100),
                "slippage_rate": str(SLIPPAGE),
            },
        }
        catalog_at = meta.get("catalog_observed_at")
        if (meta.get("base") and meta.get("venue") == key.partition(":")[0]
                and type(catalog_at) in (float, int) and 0 <= when - catalog_at < 21600):
            terms["costs"]["venue_schedule"] = {
                **describe(entry_reserve(meta)), "catalog_observed_at": catalog_at,
                "market_key": key, "quote": meta["quote"],
            }
        horizon = (math.floor(when / 300) + 1) * 300
        db.execute(
            """INSERT OR IGNORE INTO physical_forward
            (job,market,side,decision_at,close_at,facts,decision_book) VALUES(?,?,?,?,?,?,?)""",
            (
                facts["job_id"],
                facts["market_key"],
                side,
                when,
                horizon,
                json.dumps(terms),
                json.dumps(book),
            ),
        )

    def observe(self, db, key, meta, book, now):
        if not db.execute(
            """SELECT 1 FROM physical_forward WHERE market=? AND close_at BETWEEN ? AND ?
                           AND (entry_at IS NULL OR exit_at IS NULL) LIMIT 1""",
            (key, now - EXIT_GRACE, now + 300),
        ).fetchone():
            return
        sample = forward_evidence(key, meta, book, now)
        raw = json.dumps(sample, separators=(",", ":"))
        start = sample["first_received"]
        db.execute(
            """UPDATE physical_forward SET entry_at=?,entry_book=? WHERE market=? AND entry_at IS NULL
                   AND close_at>? AND decision_at<? AND close_at<=?""",
            (now, raw, key, now, start, now + 300),
        )
        db.execute(
            """UPDATE physical_forward SET exit_at=?,exit_book=? WHERE market=? AND exit_at IS NULL
                   AND close_at BETWEEN ? AND ?""",
            (now, raw, key, now - EXIT_GRACE, min(start, now)),
        )

    def claim(self, now):
        # Persist an attempt before network I/O. Restarting cannot bypass the limits.
        with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
            if not db.execute(
                """SELECT 1 FROM physical_forward WHERE close_at BETWEEN ? AND ? AND last_try<=? AND
                  ((close_at<=? AND exit_at IS NULL AND exit_tries<?)
                  OR (close_at>? AND decision_at<? AND entry_at IS NULL AND entry_tries<?)) LIMIT 1""",
                (
                    now - EXIT_GRACE,
                    now + 300,
                    now - COOLDOWN,
                    now,
                    MAX_ATTEMPTS,
                    now,
                    now,
                    MAX_ATTEMPTS,
                ),
            ).fetchone():
                return None
            db.execute("BEGIN IMMEDIATE")
            hit = db.execute(
                """SELECT job,market,side,close_at FROM physical_forward WHERE
               close_at BETWEEN ? AND ? AND last_try<=? AND
               ((close_at<=? AND exit_at IS NULL AND exit_tries<?)
                 OR (close_at>? AND entry_at IS NULL AND decision_at<? AND entry_tries<?))
               AND NOT EXISTS(SELECT 1 FROM physical_forward WHERE close_at BETWEEN ? AND ? AND last_try>?)
               ORDER BY close_at, last_try, decision_at, market LIMIT 1""",
                (
                    now - EXIT_GRACE,
                    now + 300,
                    now - COOLDOWN,
                    now,
                    MAX_ATTEMPTS,
                    now,
                    now,
                    MAX_ATTEMPTS,
                    now - EXIT_GRACE - COOLDOWN,
                    now + 300,
                    now - COOLDOWN,
                ),
            ).fetchone()
            if not hit:
                return None
            if not db.execute("UPDATE forward_quote_budget SET last_try=? WHERE id=1 AND last_try<=?",
                              (now,now-COOLDOWN)).rowcount:
                return None
            job, market, side, horizon = hit
            col = "exit_tries" if horizon <= now else "entry_tries"
            db.execute(
                f"UPDATE physical_forward SET {col}={col}+1,last_try=? WHERE job=? AND market=? AND side=?",
                (now, job, market, side),
            )
            return market

    def poll(self):
        key = self.claim(self.clock())
        if key is None and self.calibration is not None:
            key=self.calibration.claim(self.clock())
        if key is None and self.weekly_study is not None:
            key=self.weekly_study.claim(self.clock())
        if key is None and self.calibration is not None:
            from learning.team_postseal import claim as claim_postseal
            key = claim_postseal(self.calibration.path, self.clock())
        if key is not None:
            meta, book = self.quote(key)
            if self.stop.is_set():
                return
            now = self.clock()
            with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
                self.observe(db, key, meta, book, now)
                if self.calibration is not None:
                    self.calibration.observe(db,key,meta,book,now)
                if self.weekly_study is not None:
                    self.weekly_study.observe(db,key,meta,book,now)
            self.last_error = None

    def failed(self, error, at):
        self.last_error = {"type": type(error).__name__, "at": at}

    def coverage(self, db, now):
        total, started, exits, pairs = db.execute(
            """SELECT count(*),count(entry_at),count(exit_at),
           count(CASE WHEN entry_at IS NOT NULL AND exit_at IS NOT NULL AND close_at<=? THEN 1 END)
           FROM physical_forward WHERE close_at BETWEEN ? AND ?""",
            (now - EXIT_GRACE, now - 86400, now + 300),
        ).fetchone()
        self.activity = {
            "status": "observando",
            "scope": "mercados_ampliados",
            "decisions_24h": total,
            "entry_books": started,
            "exit_books": exits,
            "mature_book_pairs": pairs,
            "last_error": self.last_error,
            "asof": now,
        }

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop.clear()

        def watch():
            while not self.stop.is_set():
                try:
                    self.poll()
                except (
                    OSError,
                    ValueError,
                    TypeError,
                    KeyError,
                    ArithmeticError,
                    RuntimeError,
                    sqlite3.Error,
                    Denied,
                ) as err:
                    # The next limited attempt or regular market sample can recover a missing book.
                    self.failed(err, self.clock())
                self.stop.wait(1)

        self.thread = threading.Thread(
            target=watch, name="qunbit-qpu-observador", daemon=True
        )
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=5)
