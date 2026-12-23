"""Portfolio-only CHF marks; snapshot receipts never enter executable book history."""

import json
import zlib

from backend.identity import Denied
from paper_trading.v2_market import stamp

SCHEMA = """
CREATE TABLE IF NOT EXISTS market_valuation_receipts(
 wallet_asset TEXT NOT NULL, recorded_at REAL NOT NULL, market_key TEXT NOT NULL,
 oldest_at REAL NOT NULL, price TEXT NOT NULL, source TEXT NOT NULL,
 native_book TEXT NOT NULL, fx_book TEXT, summary TEXT NOT NULL, proof BLOB NOT NULL,
 PRIMARY KEY(wallet_asset,recorded_at)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS market_valuation_current(
 wallet_asset TEXT PRIMARY KEY, price TEXT NOT NULL, marked_at REAL NOT NULL, summary TEXT NOT NULL
) WITHOUT ROWID;
"""


class StaleValuationInput(Denied):
    def __init__(self, row, native, fx, now=None):
        super().__init__(
            409,
            "El libro o la conversión a CHF no tienen precios vigentes en ambos lados.",
        )
        self.row, self.native, self.fx = row, native, fx
        self.failures = {}
        if now is not None:
            from paper_trading.native_currency import freshness
            for name, book in (("native",native),("settlement_fx",fx)):
                if name=="settlement_fx" and row.get("quote")=="CHF":continue
                state=freshness(book,now)
                if state!="fresh":self.failures[name]=state
        self.native_fresh = now is not None and current(native,now)


def current(book, now):
    return book is not None and book.received_at is not None and book.current(now)


def recover(pending, fetch, clock):
    from paper_trading.market_orders import FX, converted

    before = clock()
    routes = {}
    needed = set()
    for key, err in pending.items():
        row, native, fx = err.row, err.native, err.fx
        venue, market = row["venue"], row["market_id"]
        if (
            key != row["market_key"]
            or key != venue + ":" + market
            or not row.get("base")
        ):
            continue
        ccy = row["quote"]
        if (ccy != "CHF" and (ccy not in FX or fx is None)) or (
            ccy == "CHF" and fx is not None
        ):
            continue
        if not current(native, before) and venue != "kraken":
            continue
        legs = [("nativo", venue, market, native)]
        if fx:
            legs.append(("fx", "kraken", FX[ccy], fx))
        stale = {
            symbol
            for _, v, symbol, book in legs
            if v == "kraken" and not current(book, before)
        }
        if stale:
            routes[key] = (row, legs)
            needed.update(stale)
    if not needed:
        return []
    receipts = fetch(needed)
    now = clock()
    marks = []
    for key, (row, legs) in routes.items():
        books = {}
        proofs = {}
        for label, venue, symbol, rest in legs:
            if current(rest, now):
                books[label] = rest
                continue
            hit = receipts.get(symbol) if venue == "kraken" else None
            if not hit or not current(hit[0], now) or hit[1].get("rest_pair") != symbol:
                break
            books[label] = hit[0]
            proofs[label] = {"snapshot": hit[1], "rest_original": rest.record()}
        if len(books) != len(legs) or not proofs:
            continue
        price = converted(books["nativo"], books.get("fx")).mid
        source = f"{row['venue']} · {row['market_id']}" + (
            " × Kraken " + legs[-1][2] if "fx" in books else ""
        )
        marks.append((key, row, price, books, proofs, source))
    return marks


def record(db, mark, now):
    key, row, price, books, proofs, source = mark
    asset = "@" + key
    if not all(current(book, now) for book in books.values()):
        return False
    oldest = min(min(b.bid_at, b.ask_at, b.received_at) for b in books.values())
    # A sold position, a newer arrival, or a relisted ticker cannot receive this mark.
    receipt_at = max(b.received_at for b in books.values())
    updated = db.execute(
        """UPDATE market_instruments SET price=?,marked_at=? WHERE wallet_asset=? AND market_key=?
        AND label=? AND marked_at<=? AND EXISTS(SELECT 1 FROM wallet WHERE asset=? AND units>0)
        AND NOT EXISTS(SELECT 1 FROM market_valuation_receipts WHERE wallet_asset=? AND (recorded_at>? OR recorded_at>=?))
        """,
        (
            str(price),
            oldest,
            asset,
            key,
            row["base"],
            oldest,
            asset,
            asset,
            receipt_at,
            now,
        ),
    ).rowcount
    if not updated:
        return False

    def dump(data):
        return json.dumps(
            data, ensure_ascii=True, separators=(",", ":"), allow_nan=False
        )

    brief = {
        k: {
            field: item["snapshot"][field]
            for field in (
                "symbol",
                "rest_pair",
                "timestamp",
                "received_at",
                "checksum",
                "depth",
            )
        }
        for k, item in proofs.items()
    }
    db.execute(
        """INSERT OR IGNORE INTO market_valuation_receipts VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (
            asset,
            now,
            key,
            oldest,
            str(price),
            source,
            dump(books["nativo"].record()),
            dump(books["fx"].record()) if "fx" in books else None,
            dump(brief),
            zlib.compress(dump(proofs).encode(), 1),
        ),
    )
    save_current(db, asset, price, oldest, now, source, books, brief)
    return True


def save_current(db, asset, price, marked, at, source, books, snaps):
    oldest = min(min(b.bid_at, b.ask_at, b.received_at) for b in books.values())
    info = {
        "usage": "solo_valoracion",
        "route": source,
        "source": "Kraken WebSocket v2 · L2" if snaps else "Libro público REST",
        "observed_at": stamp(at),
        "oldest_at": stamp(oldest),
        "snapshots": snaps,
        "legs": {
            side: {
                "source": "Kraken WebSocket v2 · L2"
                if side in snaps
                else "Libro público REST",
                "bid_at": stamp(b.bid_at),
                "ask_at": stamp(b.ask_at),
                "received_at": stamp(b.received_at),
            }
            for side, b in books.items()
        },
    }
    db.execute(
        """INSERT INTO market_valuation_current SELECT wallet_asset,price,marked_at,? FROM market_instruments
        WHERE wallet_asset=? AND price=? AND marked_at=?
        ON CONFLICT(wallet_asset) DO UPDATE SET price=excluded.price,marked_at=excluded.marked_at,summary=excluded.summary""",
        (
            json.dumps(info, ensure_ascii=True, separators=(",", ":")),
            asset,
            str(price),
            marked,
        ),
    )


def current_rest(db, row, book, now):
    from paper_trading.market_orders import inventory_key
    from paper_trading.qpu_forward import depth

    asset = inventory_key(row)
    if (
        not asset.startswith("@")
        or not row.get("native_depth")
        or book.received_at is None
        or (row.get("quote") != "CHF" and not row.get("fx_depth"))
    ):
        return
    try:
        legs = {"nativo": depth(row["native_depth"])}
        if row.get("fx_depth"):
            legs["fx"] = depth(row["fx_depth"])
    except ValueError, TypeError, KeyError, ArithmeticError:
        return
    if all(current(b, now) for b in legs.values()):
        save_current(
            db, asset, book.mid, book.received_at, now, row["source"], legs, {}
        )


def receipts_for_balances(db):
    """Only currently active position snapshots, not the historical receipt of a subsequent REST mark."""
    stamps = {}
    for r in db.execute("""SELECT i.wallet_asset,r.summary
      FROM market_instruments i JOIN wallet w ON w.asset=i.wallet_asset AND w.units>0
      JOIN market_valuation_current r ON r.wallet_asset=i.wallet_asset AND r.price=i.price AND r.marked_at=i.marked_at"""):
        stamps[r["wallet_asset"]] = json.loads(r["summary"])
    return stamps
