"""Freeze the observed Kraken BTC/CHF book for each new expanded paper fill."""

import argparse
import hashlib
import json
import logging
import sqlite3
import time
from collections import Counter
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from market_replay.episode_btc_reference import BTC, archived_books, btc_at
from market_replay.holding_episodes import seconds
from paper_trading.v2_market import SCALE
from scripts.morning_paper import ro

FILE = "episode-btc-reference.sqlite3"
LOG = logging.getLogger(__name__)
SELECT_FILL = "SELECT rowid AS seq,* FROM market_fills"
SCHEMA = """
CREATE TABLE IF NOT EXISTS anchor(id INTEGER PRIMARY KEY CHECK(id=1), wallet TEXT NOT NULL,
    activated REAL NOT NULL, after_seq INTEGER NOT NULL, fence TEXT);
CREATE TABLE IF NOT EXISTS fill_books(seq INTEGER PRIMARY KEY, identity_hash TEXT NOT NULL UNIQUE,
    request_id TEXT NOT NULL UNIQUE, filled_at REAL NOT NULL, captured_at REAL NOT NULL,
    state TEXT NOT NULL, evidence TEXT NOT NULL, sha256 TEXT NOT NULL);
"""


def canonical(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def identity(row):
    fields = (
        "seq",
        "request_id",
        "quote_id",
        "market_key",
        "wallet_asset",
        "side",
        "units",
        "gross",
        "fee",
        "at",
        "origin",
    )
    return {
        **{k: row[k] for k in fields},
        "route": "ampliados",
        "receipt_sha256": hashlib.sha256(row["receipt"].encode("utf-8")).hexdigest(),
    }


def matches_receipt(row):
    try:
        receipt = json.loads(row["receipt"])
        return (
            receipt["id"] == "M-" + row["request_id"]
            and receipt["quote_id"] == row["quote_id"]
            and all(receipt[k] == row[k] for k in ("side", "origin", "market_key"))
            and abs(seconds(receipt["at"]) - row["at"]) <= 1e-6
            and Decimal(str(receipt["quantity"])) * SCALE == row["units"]
            and Decimal(str(receipt["gross_chf"])) * 100 == row["gross"]
            and Decimal(str(receipt["fee_chf"])) * 100 == row["fee"]
        )
    except TypeError, ValueError, KeyError, ArithmeticError, OverflowError:
        return False


def first_level(book):
    """Keep unknown quantities visible independently of valid midpoint prices."""
    try:
        sizes = tuple(Decimal(str(book[k])) for k in ("bid_size", "ask_size"))
        if all(n.is_finite() and n > 0 for n in sizes):
            return sizes
    except KeyError, ArithmeticError, ValueError, TypeError:
        pass
    return None


def capture_fill(wallet, fill, captured):
    base = {
        "fill": identity(fill),
        "market": BTC,
        "captured_at": captured,
        "books": [],
        "depth_state": "sin_libro",
    }
    if not matches_receipt(fill):
        return dict(base, state="recibo_no_conciliado")
    tape = archived_books(wallet, "hp", [fill["at"]])
    # Keep every contemporaneous conflicting price or quantity at the winning clock.
    # One retained row also suffices to reproduce a stale/invalid-window exclusion.
    points = [(btc_at(fill["at"], [book]), book) for book in tape]
    valid = [
        (point["at"], book) for point, book in points if point["state"] == "admitido"
    ]
    if valid:
        latest = max(t for t, _ in valid)
        books = [book for t, book in valid if t == latest]
    else:
        books = tape[:1]
    result = btc_at(fill["at"], books)
    if result["state"] == "admitido":
        sizes = {first_level(book[2]) for book in books}
        base["depth_state"] = (
            "falta_tamano"
            if None in sizes
            else "tamanos_en_conflicto"
            if len(sizes) != 1
            else "primera_punta"
        )
    return dict(base, state=result["state"], books=books)


def wallet_hash(wallet):
    origin = wallet.execute(
        "SELECT id,asset,units,value_cents,at FROM funding ORDER BY rowid LIMIT 1"
    ).fetchone()
    if not origin:
        raise ValueError("Falta la aportación original de la cartera")
    return digest(list(origin))


def aligned(wallet, seq, expected):
    if seq:
        row = wallet.execute(SELECT_FILL + " WHERE rowid=?", (seq,)).fetchone()
        if row is None or digest(identity(row)) != expected:
            raise ValueError("Cambió la identidad de un recibo de la cartera")


def sync(data, *, clock=time.time):
    """Start at the existing head. Commit one immutable record per subsequent fill."""
    with (
        closing(sqlite3.connect(data / FILE, timeout=5)) as db,
        closing(ro(data / "paper_v2.sqlite3")) as wallet,
    ):
        db.row_factory = sqlite3.Row
        db.executescript(SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            wallet.execute("BEGIN")
            owner = wallet_hash(wallet)
            anchor = db.execute("SELECT * FROM anchor").fetchone()
            if anchor is None:
                head = wallet.execute(
                    SELECT_FILL + " ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
                fence = head["seq"] if head else 0
                db.execute(
                    "INSERT INTO anchor VALUES(1,?,?,?,?)",
                    (owner, clock(), fence, digest(identity(head)) if head else None),
                )
                return fence
            if owner != anchor["wallet"]:
                raise ValueError("El archivo pertenece a otra cartera")
            aligned(wallet, anchor["after_seq"], anchor["fence"])
            last = db.execute(
                "SELECT seq,identity_hash FROM fill_books ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            if last:
                aligned(wallet, *last)
            cursor = last["seq"] if last else anchor["after_seq"]
            for fill in wallet.execute(
                SELECT_FILL + " WHERE rowid>? ORDER BY rowid", (cursor,)
            ):
                now = clock()
                if fill["at"] > now:
                    break  # Retry the same fill when the receiving clock has caught up.
                proof = capture_fill(wallet, fill, now)
                db.execute(
                    "INSERT INTO fill_books VALUES(?,?,?,?,?,?,?,?)",
                    (
                        fill["seq"],
                        digest(proof["fill"]),
                        fill["request_id"],
                        fill["at"],
                        now,
                        proof["state"],
                        canonical(proof),
                        digest(proof),
                    ),
                )
                cursor = fill["seq"]
            return cursor


class Follower:
    """Tolerate optional archive failures independently of the paper JSON export."""

    def __init__(self, directory):
        self.data = Path(directory)
        self.last = None
        self.error = None

    def poll(self, head=None):
        try:
            if head is None:
                with closing(ro(self.data / "paper_v2.sqlite3")) as wallet:
                    head = wallet.execute(
                        "SELECT coalesce(max(rowid),0) FROM market_fills"
                    ).fetchone()[0]
            if self.last != head or not (self.data / FILE).is_file():
                self.last = sync(self.data)
            self.error = None
        except (OSError, sqlite3.Error, ValueError, ArithmeticError) as exc:
            if type(exc) != self.error:
                LOG.warning(
                    "No se pudo conservar la referencia BTC/CHF (%s). Se reintentará.",
                    type(exc).__name__,
                )
            self.error = type(exc)
            self.last = None


def read_fill(db, fill):
    """Return original five-field tape for btc_at(), bound to the exact source receipt."""
    row = db.execute("SELECT * FROM fill_books WHERE seq=?", (fill["seq"],)).fetchone()
    if not row:
        return None
    proof = json.loads(row["evidence"])
    if (
        digest(proof) != row["sha256"]
        or identity(fill) != proof["fill"]
        or digest(proof["fill"]) != row["identity_hash"]
        or proof["state"] != row["state"]
        or proof["market"] != BTC
        or row["request_id"] != fill["request_id"]
        or row["filled_at"] != fill["at"]
        or row["captured_at"] != proof["captured_at"]
        or row["captured_at"] < fill["at"]
    ):
        raise ValueError("El recibo o la huella de la referencia BTC/CHF no coinciden")
    if (
        proof["state"] != "recibo_no_conciliado"
        and btc_at(fill["at"], proof["books"])["state"] != proof["state"]
    ):
        raise ValueError("La selección BTC/CHF no reproduce su cobertura")
    return proof


def coverage(data):
    with (
        closing(ro(data / FILE)) as db,
        closing(ro(data / "paper_v2.sqlite3")) as wallet,
    ):
        db.execute("BEGIN")
        wallet.execute("BEGIN")
        anchor = db.execute("SELECT * FROM anchor").fetchone()
        if not anchor or wallet_hash(wallet) != anchor["wallet"]:
            raise ValueError("La cartera del archivo no está acreditada")
        aligned(wallet, anchor["after_seq"], anchor["fence"])
        states, depth, sides = Counter(), Counter(), Counter()
        for fill in wallet.execute(
            SELECT_FILL + " WHERE rowid>? ORDER BY rowid", (anchor["after_seq"],)
        ):
            proof = read_fill(db, fill)
            states[proof["state"] if proof else "pendiente_de_captura"] += 1
            if proof:
                depth[proof["depth_state"]] += 1
            sides[fill["side"]] += 1
        saved = db.execute("SELECT count(*) FROM fill_books").fetchone()[0]
        if saved != sum(depth.values()):
            raise ValueError("Hay referencias sin su recibo original")
        return {
            "activado": anchor["activated"],
            "despues_de_fila": anchor["after_seq"],
            "ejecuciones": sum(sides.values()),
            "por_lado": dict(sides),
            "por_estado": dict(states),
            "profundidad": dict(depth),
        }


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--data", type=Path, default=Path("data/qunbit-v02"))
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sync", action="store_true")
    mode.add_argument("--coverage", action="store_true")
    args = cli.parse_args()
    if args.sync:
        sync(args.data)
    print(json.dumps(coverage(args.data), ensure_ascii=False))
