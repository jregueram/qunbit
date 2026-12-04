"""Private paper-receipt evidence. Reads trading journals and writes only the export sidecar."""

import json
import math
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime
from decimal import Decimal
from itertools import pairwise
from statistics import fmean

from agents.quantum_allocation import MODEL_NAME, TARGETS, AUTONOMOUS_TARGETS
from backend.verdicts import readonly
from engines.quantum.physical import digest
from paper_trading.universe_strategy import automatic_id
from paper_trading.v2_market import BAR_SECONDS
from paper_trading.v2_opportunities import WINDOWS


def epoch(value):
    return datetime.fromisoformat(value).timestamp()


def verify(proof):
    """Recalculate the archived hash and gross price-rule edge without a live market or DB."""
    try:
        bars = proof["bars"]
        when = proof["decision_at"]
        if not (proof["version"] == 1 and 0 < when <= proof["filled_at"]
                and 0 < proof["window"] <= len(bars) <= 32):
            return False
        if any(not (0 < close <= known <= when and math.isfinite(price) and price > 0)
               for close, price, known in bars):
            return False
        if any(b[0] - a[0] != BAR_SECONDS for a, b in pairwise(bars)):
            return False
        if digest([*proof["hash_prefix"], proof["asset"], proof["source"], bars]) != proof["input_hash"]:
            return False
        if proof["route"] == "extended":
            if proof["order_id"] != "M-" + automatic_id(proof["asset"], proof["input_hash"], "buy"):
                return False
        elif proof["route"] != "core":
            return False
        book = proof["book"]
        bid, ask = (Decimal(str(book[k])) for k in ("bid", "ask"))
        if not (bid.is_finite() and ask.is_finite() and 0 < bid <= ask):
            return False
        if any(not 0 <= when - book[k] <= 60 for k in ("bid_at","ask_at","received_at")):
            return False
        midpoint = float((bid + ask) / 2)
        prices = [p for _, p, _ in bars[-proof["window"]:]]
        rule = proof["rule"]
        if rule == "momentum":
            edge = midpoint / prices[0] - 1
        elif rule == "reversion":
            edge = fmean(prices) / midpoint - 1
        elif rule == "ma_cross":
            edge = fmean(prices[-max(2,len(prices)//3):]) / fmean(prices) - 1
        elif rule == "breakout":
            edge = max(0,midpoint/max(prices)-1) - max(0,min(prices)/midpoint-1)
        else:
            return False
        return edge > 0 and math.isclose(100 * edge, proof["edge_pct"], abs_tol=1e-10, rel_tol=1e-10)
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return False


def extended_inputs(receipt, journal):
    vote = receipt.get("committee") or {}
    signal = vote.get("signal_evidence")
    if not signal or journal is None:
        return None
    key = receipt["market_key"]
    when = vote["decision_at"]
    filled = epoch(receipt["at"])
    closes = signal["last_closes"]
    if (vote["asset"] != key or vote["side"] != "buy" or filled >= vote["expires_at"]
            or signal["quote_currency"] != receipt["quote_currency"] or not closes):
        return None
    rows = journal.execute("""SELECT close_at,close_price,known FROM bars WHERE market=?
        AND close_at<=? AND known<=? ORDER BY close_at DESC LIMIT ?""",
        (key,closes[-1]["close_at"],when,max(WINDOWS))).fetchall()[::-1]
    bars = []
    for row in rows:
        if bars and row[0] - bars[-1][0] != BAR_SECONDS:
            bars.clear()
        bars.append(list(row))
    if bars[-len(closes):] != [[c["close_at"],c["price"],c["known_at"]] for c in closes]:
        return None
    prefix = matching_prefix(vote["input_hash"], key, signal["source"], bars)
    if prefix is None:
        return None
    return dict(version=1, route="extended", asset=key, order_id=receipt["id"], source=signal["source"],
                quote=signal["quote_currency"], filled_at=filled, decision_at=when,
                rule=signal["rule"], window=signal["window"], edge_pct=signal["rule_edge_pct"],
                book=signal["native_book"], bars=bars, hash_prefix=prefix,
                input_hash=vote["input_hash"], hash_origin="decision")


def matching_prefix(fingerprint, asset, source, bars):
    for version, targets in ((2, TARGETS), (3, AUTONOMOUS_TARGETS)):
        prefix = [MODEL_NAME, version, list(targets)]
        if digest([*prefix, asset, source, bars]) == fingerprint:
            return prefix
    return None


def core_inputs(receipt, wallet):
    asset = receipt["asset"]
    row = wallet.execute("""SELECT f.at,c.books,s.report,
        (SELECT a.bar_hash FROM automatic_signals a WHERE a.cycle=f.cycle AND a.asset=f.asset AND a.side=f.side)
        FROM fills f JOIN cycles c ON c.id=f.cycle JOIN scans s ON s.cycle=f.cycle
        WHERE f.id=? AND f.cycle=? AND f.asset=? AND f.side='buy'""",
        (receipt["id"],receipt["cycle"],asset)).fetchone()
    if not row:
        return None
    when, books, report, fingerprint = row
    decision = json.loads(report).get(asset, {})
    signal, history = decision.get("selected"), decision.get("history")
    if not (signal and history and signal["asset"] == asset and signal["side"] == "buy"
            and history["interval_s"] == BAR_SECONDS and 0 < history["bars"] <= max(WINDOWS)):
        return None
    bars = [[t,float(price),known] for t,price,known in wallet.execute("""SELECT closed_at,price,known_at
        FROM strategy_bars WHERE asset=? AND source=? AND closed_at BETWEEN ? AND ? AND known_at<=?
        ORDER BY closed_at""",(asset,history["source"],epoch(history["first_close_at"]),
                              epoch(history["last_close_at"]),when))]
    if len(bars) != history["bars"] or not math.isclose(max(r[2] for r in bars),
            epoch(history["latest_received_at"]),rel_tol=0,abs_tol=1e-6):
        return None
    prefix = matching_prefix(fingerprint, asset, history["source"], bars) if fingerprint else [MODEL_NAME, 2, list(TARGETS)]
    if prefix is None:
        return None
    return dict(version=1, route="core", asset=asset, order_id=receipt["id"], source=history["source"],
                quote="CHF", filled_at=when, decision_at=when, rule=signal["rule"], window=signal["window"],
                edge_pct=signal["edge_pct"], book=json.loads(books)[asset], bars=bars, hash_prefix=prefix,
                input_hash=fingerprint or digest([*prefix,asset,history["source"],bars]),
                hash_origin="decision" if fingerprint else "reconstructed")


@contextmanager
def private_archive(directory, wallet):
    """Keep immutable inputs by executed receipt across atomic JSON regenerations and candle expiry."""
    with ExitStack() as stack:
        cache = stack.enter_context(closing(sqlite3.connect(directory / "buy-inputs.sqlite3", timeout=5)))
        cache.execute("CREATE TABLE IF NOT EXISTS inputs(identity TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        journal = None

        def capture(receipt):
            nonlocal journal
            if receipt["side"] != "buy" or receipt.get("origin") != "automatic":
                return None
            extended = receipt.get("cycle") is None
            vote = receipt.get("committee") or {}
            if extended and not vote.get("signal_evidence"):
                return None
            identity = digest([receipt["id"], receipt["at"], receipt.get("cycle"), receipt["asset"],
                               receipt.get("market_key") if extended else None, receipt["quantity"], receipt["gross_chf"],
                               receipt["fee_chf"], vote.get("input_hash")])
            cached = cache.execute("SELECT payload FROM inputs WHERE identity=?", (identity,)).fetchone()
            if cached:
                try:
                    cached_proof = json.loads(cached[0])
                except (TypeError, ValueError):
                    cached_proof = None
                if cached_proof and verify(cached_proof) and cached_proof["order_id"] == receipt["id"]:
                    if not extended or (cached_proof["input_hash"] == vote.get("input_hash")
                                        and cached_proof["rule"] == vote["signal_evidence"].get("rule")
                                        and cached_proof["window"] == vote["signal_evidence"].get("window")):
                        return cached_proof
            if extended and journal is None:
                path = directory / "universe-strategy.sqlite3"
                if path.is_file():
                    journal = stack.enter_context(closing(readonly(path)))
            try:
                proof = extended_inputs(receipt, journal) if extended else core_inputs(receipt, wallet)
            except (ArithmeticError, KeyError, TypeError, ValueError, IndexError):
                # Legacy receipts remain exportable at their original evidence coverage.
                return None
            if proof and verify(proof):
                with cache:
                    cache.execute("""INSERT INTO inputs VALUES(?,?) ON CONFLICT(identity)
                        DO UPDATE SET payload=excluded.payload""", (identity,json.dumps(proof,allow_nan=False)))
                return proof
            return None

        yield capture
