"""Impide volver a gastar un nivel de liquidez hasta observar que salió del libro."""

import json
from decimal import Decimal

SCHEMA = """
CREATE TABLE IF NOT EXISTS spent_levels(
 asset TEXT NOT NULL,side TEXT NOT NULL,price TEXT NOT NULL,
 spent_at REAL NOT NULL,withdrawn_at REAL,PRIMARY KEY(asset,side,price)
) WITHOUT ROWID;
"""


def level(price):
    return format(price.normalize(), "f")


def spend(db, asset, side, price, now):
    db.execute(
        """INSERT INTO spent_levels VALUES (?,?,?,?,NULL) ON CONFLICT(asset,side,price)
        DO UPDATE SET spent_at=excluded.spent_at,withdrawn_at=NULL""",
        (asset, side, level(price), now),
    )


def migrate(db):
    if db.execute("SELECT 1 FROM stats_migrations WHERE version=4").fetchone():
        return
    for row in db.execute(
        """SELECT f.asset,f.side,f.at,c.books FROM fills f
        JOIN cycles c ON c.id=f.cycle ORDER BY f.id"""
    ):
        touch = "ask" if row["side"] == "buy" else "bid"
        price = Decimal(json.loads(row["books"])[row["asset"]][touch])
        spend(db, row["asset"], row["side"], price, row["at"])
    db.execute("INSERT INTO stats_migrations VALUES(4)")


def observe(db, books, now):
    # An older quote cannot execute once it has aged out of the market's 60s window.
    db.execute("DELETE FROM spent_levels WHERE withdrawn_at<?", (now - 60,))
    withdrawn = []
    for asset, side, text_price, spent in db.execute(
        "SELECT asset,side,price,spent_at FROM spent_levels WHERE withdrawn_at IS NULL"
    ):
        book = books[asset]
        if not book.current(now):
            continue
        price = Decimal(text_price)
        if side == "buy":
            left, observed = book.ask > price, book.ask_at
        else:
            left, observed = book.bid < price, book.bid_at
        # A better touch can conceal the consumed level; only a worse touch
        # proves that no order remained available there. Ignore old evidence.
        if left and observed > spent:
            withdrawn.append((observed, asset, side, text_price))
    db.executemany(
        "UPDATE spent_levels SET withdrawn_at=? WHERE asset=? AND side=? AND price=?",
        withdrawn,
    )


def available(db, asset, side, book):
    price, observed = (
        (book.ask, book.ask_at) if side == "buy" else (book.bid, book.bid_at)
    )
    return touch_available(db, asset, side, price, observed)


def touch_available(db, asset, side, price, observed):
    retired = db.execute(
        "SELECT max(withdrawn_at) FROM spent_levels WHERE asset=? AND side=?", (asset,side)
    ).fetchone()[0]
    if retired is not None and observed < retired:
        return False
    row = db.execute(
        "SELECT withdrawn_at FROM spent_levels WHERE asset=? AND side=? AND price=?",
        (asset, side, level(price)),
    ).fetchone()
    return row is None or (row[0] is not None and observed > row[0])
