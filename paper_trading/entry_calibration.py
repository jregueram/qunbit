"""Mide propuestas de compra con dos libros observados y agrupa rendimientos por tiempo."""

import json
import sqlite3
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
from statistics import fmean

from backend.identity import Denied
from backend.verdicts import readonly
from paper_trading.entry_fees import AS_OF, describe, entry_reserve
from paper_trading.market_orders import check_market_lot, converted, remaining_levels
from paper_trading.qpu_forward import (
    COOLDOWN,
    EXIT_GRACE,
    MAX_ATTEMPTS,
    depth,
    evidence,
    positive_size,
)
from paper_trading.v2_market import SCALE
from paper_trading.v2_opportunities import SIZES
from paper_trading.v2_sizing import FEE, MIN_FEE_CENTS, SLIPPAGE, amount, reserved_fee_cents

HORIZON = 900
RUN = 3
PILOT_PCT = 100 * min(SIZES)
COST_EVIDENCE = f"entry-reserve/{AS_OF}/paper-{FEE}/slip-{SLIPPAGE}/minimum-{MIN_FEE_CENTS}/v1"


def admission_state(published):
    allowed = published.get("buys_allowed", True)
    # Historical loss streaks remain auditable; read their old lock as pilot admission.
    if not allowed and published.get("status") == "proteccion":
        allowed = True
    current = published.get("cost_evidence") == COST_EVIDENCE
    graduated = bool(current and allowed and published.get("graduated"))
    return {**published, "buys_allowed": allowed, "graduated": graduated,
            "positive_run": published.get("positive_run",0) if current else 0,
            "negative_run": published.get("negative_run",0),
            "max_asset_pct": (None if graduated else PILOT_PCT) if allowed else 0,
            "status":"proteccion" if not allowed else "admitiendo" if graduated else "recopilando",
            "scope":"compras_automaticas_mercados_ampliados"}


PAIRS_SCHEMA = """
CREATE TABLE IF NOT EXISTS {table}(
 signal TEXT PRIMARY KEY,market TEXT NOT NULL,instrument TEXT NOT NULL,block INTEGER NOT NULL,
 proposed REAL NOT NULL,due REAL NOT NULL,units INTEGER NOT NULL,representative INTEGER NOT NULL,
 entry TEXT NOT NULL,facts TEXT NOT NULL,capital INTEGER,reason TEXT,exit_at REAL,exit TEXT,pnl INTEGER,
 tries INTEGER NOT NULL DEFAULT 0,last_try REAL NOT NULL DEFAULT 0
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS {index}_due ON {table}(due,market);
CREATE INDEX IF NOT EXISTS {index}_block ON {table}(block,instrument,representative);
"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS entry_blocks(
 block INTEGER PRIMARY KEY,published REAL NOT NULL,body TEXT NOT NULL);
"""


def funds(depth_db, meta, book, side, units, fx_order=None):
    """Same native/FX consumption as the execution ledger, using only reads."""
    try:
        remaining_levels(depth_db, meta, side, units, persist_observations=False, fx_order=fx_order)
    except Denied:
        return False
    displayed = book.ask_size if side == "buy" else book.bid_size
    return units <= displayed * SCALE


def clean_book(key, meta, book, at):
    item = evidence(key, meta, book, at)
    if book != converted(
        depth(item["native_book"]), depth(item["fx_book"]) if item["fx_book"] else None
    ):
        raise ValueError("Conversión de profundidad no verificable")
    return item


class PairedEntries:
    def __init__(self, path, wallet):
        self.path, self.wallet = Path(path), Path(wallet)
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(PAIRS_SCHEMA.format(table=self.table, index=self.index))

    def record(self, db, wallet, key, signal, sample, report, state, when):
        if db.execute(
            f"SELECT 1 FROM {self.table} WHERE signal=?", (signal,)
        ).fetchone():
            return
        meta = sample.get("audit_depth")
        if not meta:
            return
        book = sample["book"]
        units = int(positive_size(report["quantity_before_qpu"]) * SCALE)
        if units <= 0:
            return
        entered = clean_book(key, meta, book, when)
        bidir = 2 if entered["fx_book"] else 1
        try:
            conversion = check_market_lot(meta,"buy",units)
            _, gross, fee = amount(book, "buy", units, legs=bidir, settled_chf=D(conversion["settlement_chf"]) if conversion else None)
            can_enter = funds(wallet, meta, book, "buy", units, conversion)
            reason = None if can_enter else "profundidad_entrada"
        except Denied:
            gross=fee=conversion=None
            can_enter=False
            reason="minimo_entrada"
        row = sample["row"]
        instrument = row.get("instrument_id") or row["base"]
        block = int(when // HORIZON) * HORIZON
        first = not db.execute(
            f"SELECT 1 FROM {self.table} WHERE block=? AND instrument=? AND representative=1",
            (block, instrument),
        ).fetchone()
        info = {
            "cycle": report.get("signal_cycle"),
            "source": sample["source"],
            "policy": state["status"],
            "bbo_available": can_enter,
            "entry_gross_cents": gross,
            "entry_fee_cents": fee,
            "legs": bidir,
            "fx_order": conversion,
            "fee_rate": str(FEE),
            "min_fee_cents": MIN_FEE_CENTS,
            "slippage": str(SLIPPAGE),
            **report.get("study_facts", {}),
        }
        # Freeze the economic hurdle available with this proposal before the exit is known.
        schedule = report.get("entry_fee_reserve")
        if schedule and can_enter:
            rates = schedule["per_side_bps"]
            if len(rates) != bidir:
                raise ValueError("La reserva de entrada debe cubrir todos los tramos")
            info["cost_schedule"] = schedule
            info["reserved_entry_fee_cents"] = reserved_fee_cents(gross, rates)
            if all(row.get(k) for k in ("venue","base","quote")) and schedule == describe(entry_reserve(row)):
                info["cost_evidence"] = COST_EVIDENCE
        db.execute(
            f"""INSERT OR IGNORE INTO {self.table}(signal,market,instrument,block,proposed,due,units,representative,
                   entry,facts,capital,reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                signal,
                key,
                instrument,
                block,
                when,
                when + HORIZON,
                units,
                int(first),
                json.dumps(entered),
                json.dumps(info),
                gross + fee if can_enter else None,
                reason,
            ),
        )

        if self.table=="entry_probes" and first and can_enter:
            try:
                from learning.team_forward import freeze
                freeze(db,self.path.parent,signal,key,when,units,gross,fee,report)
            except (OSError,sqlite3.Error,ValueError,KeyError,TypeError,ArithmeticError):
                import logging
                logging.getLogger(__name__).exception("No se pudo sellar la comparación del comité paper")

    def pending(self, db, now):
        return {
            r[0]
            for r in db.execute(
                f"""SELECT DISTINCT market FROM {self.table} WHERE due BETWEEN ? AND ?
              AND reason IS NULL AND exit_at IS NULL""",
                (now - EXIT_GRACE, now),
            )
        }

    def observe(self, db, key, meta, book, now):
        waiting = db.execute(
            f"""SELECT signal,units,due,facts,capital FROM {self.table} WHERE market=? AND
                  due BETWEEN ? AND ? AND reason IS NULL AND exit_at IS NULL""",
            (key, now - EXIT_GRACE, now),
        ).fetchall()
        if not waiting:
            return
        fresh = clean_book(key, meta, book, now)
        with closing(readonly(self.wallet)) as wallet:
            for signal, units, due, info, cash in waiting:
                if fresh["first_received"] < due:
                    continue
                facts = json.loads(info)
                legs = 2 if fresh["fx_book"] else 1
                same_model = (
                    facts["legs"] == legs
                    and facts["fee_rate"] == str(FEE)
                    and facts["slippage"] == str(SLIPPAGE)
                    and facts["min_fee_cents"] == MIN_FEE_CENTS
                )
                try:
                    conversion = check_market_lot(meta,"sell",units)
                    enough = funds(wallet,meta,book,"sell",units,conversion)
                    _,gross,fee = amount(book,"sell",units,legs=legs,settled_chf=D(conversion["settlement_chf"]) if conversion else None)
                    reason = None if enough else "profundidad_salida"
                    if gross <= fee:
                        reason = "importe_insuficiente_salida"
                except Denied:
                    gross=fee=conversion=None
                    enough=False
                    reason="minimo_salida"
                if not same_model or (legs==2 and "fx_order" not in facts):
                    reason = "costes_cambiados"
                item = {
                    **fresh,
                    "bbo_available": enough,
                    "gross_cents": gross,
                    "fee_cents": fee,
                    "fx_order": conversion,
                }
                if not reason and "cost_schedule" in facts:
                    stressed_exit_fee = reserved_fee_cents(gross, facts["cost_schedule"]["per_side_bps"])
                    committed_capital = facts["entry_gross_cents"] + facts["reserved_entry_fee_cents"]
                    item.update(reserved_exit_fee_cents=stressed_exit_fee,
                                reserved_pnl_cents=gross - stressed_exit_fee - committed_capital,
                                reserved_capital_cents=committed_capital)
                db.execute(
                    f"""UPDATE {self.table} SET reason=?,exit=?,exit_at=?,pnl=? WHERE signal=? AND exit_at IS NULL""",
                    (
                        reason,
                        json.dumps(item),
                        now,
                        gross - fee - cash if not reason else None,
                        signal,
                    ),
                )

    def claim(self, now):
        params = (now - EXIT_GRACE, now, MAX_ATTEMPTS, now - COOLDOWN)
        due = f"""SELECT signal,market FROM {self.table} WHERE due BETWEEN ? AND ? AND tries<? AND last_try<=?
              AND reason IS NULL AND exit_at IS NULL ORDER BY representative DESC,tries,due,market LIMIT 1"""
        with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
            if not db.execute(due, params).fetchone():
                return None
            db.execute("BEGIN IMMEDIATE")
            hit = db.execute(due, params).fetchone()
            if (
                not hit
                or not db.execute(
                    "UPDATE forward_quote_budget SET last_try=? WHERE id=1 AND last_try<=?",
                    (now, now - COOLDOWN),
                ).rowcount
            ):
                return None
            db.execute(
                f"UPDATE {self.table} SET tries=tries+1,last_try=? WHERE signal=?",
                (now, hit[0]),
            )
            return hit[1]


class EntryCalibration(PairedEntries):
    table = "entry_probes"
    index = "probe"

    def __init__(self, path, wallet):
        super().__init__(path, wallet)
        self.state = admission_state({})
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(SCHEMA)
            from learning.team_postseal import install
            install(db)

    def pending(self, db, now):
        result = super().pending(db, now)
        marks = db.execute("""SELECT DISTINCT market FROM team_forward_books WHERE marked IS NULL
                              AND sealed<? AND deadline>=?""", (now, now))
        return result.union(row[0] for row in marks)

    def observe(self, db, key, meta, book, now):
        super().observe(db, key, meta, book, now)
        from learning.team_postseal import observe
        try:
            observe(db, self.wallet, key, meta, book, now)
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, ArithmeticError, Denied):
            import logging
            logging.getLogger(__name__).exception("Optional post-decision entry observation failed")

    def published(self, now):
        """One read of the most recent policy already published at execution time."""
        with closing(readonly(self.path)) as db:
            row = db.execute("SELECT body FROM entry_blocks WHERE published<=? ORDER BY block DESC LIMIT 1",
                             (now,)).fetchone()
        return admission_state(json.loads(row["body"]) if row else {})

    def policy(self, now):
        # The whole 15-minute formation interval, forward marking interval and
        # publication tolerance must have elapsed, including for unanswered quotes.
        with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
            db.row_factory = sqlite3.Row
            last = db.execute(
                "SELECT block,body FROM entry_blocks WHERE published<=? ORDER BY block DESC LIMIT 1",
                (now,),
            ).fetchone()
            previous = admission_state(json.loads(last["body"]) if last else {})
            until = now - 2 * HORIZON - EXIT_GRACE
            blocks = [
                r[0]
                for r in db.execute(
                    "SELECT DISTINCT block FROM entry_probes WHERE block>? AND block<=? ORDER BY block",
                    (last["block"] if last else -1, until),
                )
            ]
            for block in blocks:
                rows = db.execute(
                    """SELECT proposed,exit_at,pnl,capital,
                              json_extract(facts,'$.cost_evidence') AS cost_evidence,
                              json_extract(exit,'$.reserved_pnl_cents') AS reserved_pnl,
                              json_extract(exit,'$.reserved_capital_cents') AS reserved_capital
                       FROM entry_probes WHERE block=? AND representative=1
                                  AND proposed<=? ORDER BY proposed,signal""",
                    (block, now),
                ).fetchall()
                if not rows:
                    continue
                valid = [
                    r
                    for r in rows
                    if r["exit_at"] is not None
                    and r["exit_at"] <= now
                    and r["pnl"] is not None
                    and r["capital"] > 0
                ]
                booked_score = (
                    fmean(10000 * r["pnl"] / r["capital"] for r in valid)
                    if valid
                    else None
                )
                score = (fmean(
                    10000 * r["reserved_pnl"] / r["reserved_capital"] if r["reserved_pnl"] is not None
                    else 10000 * r["pnl"] / r["capital"] for r in valid
                ) if valid else None)
                qualified = len(valid) >= 2 and 3 * len(valid) >= 2 * len(rows)
                verified = [r for r in valid if r["cost_evidence"] == COST_EVIDENCE and
                            r["reserved_pnl"] is not None and (r["reserved_capital"] or 0)>0]
                ready = len(verified)>=2 and 3*len(verified)>=2*len(rows) and len(verified)==len(valid)
                first = min(r["proposed"] for r in rows)
                end = max(
                    r["exit_at"]
                    if r["exit_at"] and r["exit_at"] <= now
                    else r["proposed"] + HORIZON + EXIT_GRACE
                    for r in rows
                )
                overlap = first < previous.get("last_window_end", 0)
                positive, negative = (
                    previous.get("positive_run", 0),
                    previous.get("negative_run", 0),
                )
                last_block = previous.get("last_independent_block")
                allowed = previous.get("buys_allowed", True)
                graduated = previous.get("graduated",False)
                if not overlap:
                    if last_block is not None and block - last_block > 2 * HORIZON:
                        positive = negative = 0
                    positive = positive + 1 if ready and score > 0 else 0
                    negative = negative + 1 if qualified and score < 0 else 0
                    if negative >= RUN:
                        graduated = False
                    if positive >= RUN:
                        allowed = True
                        graduated = True
                previous = admission_state({
                    "buys_allowed": allowed,
                    "graduated": graduated,
                    "cost_evidence": COST_EVIDENCE,
                    "verified_under_current_costs": len(verified),
                    "positive_run": positive,
                    "negative_run": negative,
                    "last_independent_block": last_block if overlap else block,
                    "last_window_end": previous.get("last_window_end", 0)
                    if overlap
                    else end,
                    "block": block,
                    "qualified": qualified,
                    "overlap": overlap,
                    "instruments": len(rows),
                    "priced": len(valid),
                    "mean_net_bps": round(score, 5) if score is not None else None,
                    "mean_booked_bps": round(booked_score, 5) if booked_score is not None else None,
                    "priced_with_fee_reserve": sum(r["reserved_pnl"] is not None for r in valid),
                    "published_at": now,
                })
                db.execute(
                    "INSERT OR IGNORE INTO entry_blocks VALUES(?,?,?)",
                    (block, now, json.dumps(previous)),
                )
            self.state = previous
            representative, observed, matured, priced = db.execute(
                """
                 SELECT count(CASE WHEN representative=1 THEN 1 END),count(*),
                        count(CASE WHEN due+?<=? THEN 1 END),
                        count(CASE WHEN exit_at<=? AND pnl IS NOT NULL THEN 1 END)
                 FROM entry_probes WHERE block>=? AND proposed BETWEEN ? AND ?""",
                (
                    EXIT_GRACE,
                    now,
                    now,
                    int((now - 86400) // HORIZON) * HORIZON,
                    now - 86400,
                    now,
                ),
            ).fetchone()
            self.state = {
                **self.state,
                "proposals_24h": observed,
                "representatives_24h": representative,
                "mature_24h": matured,
                "paired_24h": priced,
            }
        return self.state
