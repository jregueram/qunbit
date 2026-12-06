"""Persistent per-source minute and lifetime totals for the autonomous portfolio."""

from paper_trading.v2_market import PAIRS, stamp
from paper_trading.v2_stream import PUBLIC_SOURCES

SCHEMA = """
CREATE TABLE IF NOT EXISTS stats_migrations(version INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS detail_expiry(id INTEGER PRIMARY KEY,at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS detail_expiry_time ON detail_expiry(at);
CREATE TABLE IF NOT EXISTS history(bucket INTEGER NOT NULL,source TEXT NOT NULL,first_at REAL NOT NULL,
 last_at REAL NOT NULL,first_scanned REAL,cycles INTEGER NOT NULL,scanned_cycles INTEGER NOT NULL,
 candidates INTEGER NOT NULL,feasible INTEGER NOT NULL,buys INTEGER NOT NULL,sells INTEGER NOT NULL,
 last_equity INTEGER NOT NULL,PRIMARY KEY(bucket,source)) WITHOUT ROWID;
"""
UPSERT = """
INSERT INTO history VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
 ON CONFLICT(bucket,source) DO UPDATE SET
 first_at=min(first_at,excluded.first_at),last_at=max(last_at,excluded.last_at),
 first_scanned=coalesce(min(first_scanned,excluded.first_scanned),first_scanned,excluded.first_scanned),
 cycles=cycles+excluded.cycles,scanned_cycles=scanned_cycles+excluded.scanned_cycles,
 candidates=candidates+excluded.candidates,feasible=feasible+excluded.feasible,
 buys=buys+excluded.buys,sells=sells+excluded.sells,
 last_equity=CASE WHEN excluded.last_at>=last_at THEN excluded.last_equity ELSE last_equity END
"""


def record(db, at, source, candidates, feasible, buys, sells, equity):
    values = (
        source,
        at,
        at,
        at if candidates is not None else None,
        1,
        int(candidates is not None),
        candidates or 0,
        feasible or 0,
        buys,
        sells,
        equity,
    )
    db.executemany(UPSERT, [(int(at) // 60, *values), (-1, *values)])


def migrate(db):
    if not db.execute("SELECT 1 FROM stats_migrations WHERE version=2").fetchone():
        db.execute("""INSERT OR IGNORE INTO detail_expiry SELECT id,at FROM cycles c
            WHERE NOT EXISTS(SELECT 1 FROM fills f WHERE f.cycle=c.id)""")
        db.execute("INSERT INTO stats_migrations VALUES(2)")
    if db.execute("SELECT 1 FROM stats_migrations WHERE version=1").fetchone():
        return
    rows = db.execute("""SELECT c.at,c.source,s.candidates,s.feasible,
        (SELECT count(*) FROM fills f WHERE f.cycle=c.id AND side='buy'),
        (SELECT count(*) FROM fills f WHERE f.cycle=c.id AND side='sell'),c.equity
        FROM cycles c LEFT JOIN scans s ON c.id=s.cycle ORDER BY c.id""")
    for row in rows:
        record(db, *row)
    db.execute("INSERT INTO stats_migrations VALUES(1)")


def compact(db, now, latest, limit=512):
    """Retain every fill's complete context and the last hour/40 books."""
    # Keep seven days of extended CHF mark changes plus each asset's preceding
    # valuation, including a position that has not changed price for weeks.
    db.execute("""DELETE FROM market_mark_history WHERE (wallet_asset, first_cycle) IN (
        SELECT h.wallet_asset,h.first_cycle FROM market_mark_history h WHERE h.recorded_at<?
        AND EXISTS(SELECT 1 FROM market_mark_history n WHERE n.wallet_asset=h.wallet_asset
                   AND n.first_cycle>h.first_cycle AND n.recorded_at<?) LIMIT ?)""",
        (now-7*86400, now-7*86400, limit))
    rows = db.execute(
        """SELECT id FROM detail_expiry WHERE at<? AND id<=?
        ORDER BY at LIMIT ?""",
        (now - 3600, latest - 40, limit),
    ).fetchall()
    ids = [tuple(row) for row in rows]
    if ids:
        for query in (
            "DELETE FROM scans WHERE cycle=?",
            "DELETE FROM advice_used WHERE cycle=?",
            "DELETE FROM cycles WHERE id=?",
            "DELETE FROM detail_expiry WHERE id=?",
        ):
            db.executemany(query, ids)
        db.execute("""DELETE FROM quantum_reports WHERE signal_cycle<? AND NOT EXISTS
            (SELECT 1 FROM advice_used WHERE quantum_cycle=quantum_reports.signal_cycle)""", (latest - 40,))
        db.execute("""DELETE FROM committee_reports WHERE signal_cycle<? AND NOT EXISTS
            (SELECT 1 FROM advice_used WHERE advice_used.signal_cycle=committee_reports.signal_cycle)""",(latest-40,))


def equity_series(db, max_points=500):
    """Keep both ends of the account history in a bounded dashboard series."""
    return db.execute("""
        WITH readings AS (
            SELECT last_at AS at,last_equity AS equity FROM history WHERE bucket>=0
            UNION
            SELECT at,equity FROM cycles
        ), ranked AS (
            SELECT at,equity,row_number() OVER (ORDER BY at,equity) AS n,
                   count(*) OVER () AS total FROM readings
        )
        SELECT at,equity FROM ranked
        WHERE n=1 OR n=total OR total<=?
           OR (n-1)*(?-1)/(total-1)>(n-2)*(?-1)/(total-1)
        ORDER BY at,equity
        """, (max_points, max_points, max_points)).fetchall()


def lifetime(db, state):
    query = """SELECT min(first_at), max(last_at), min(first_scanned), sum(cycles), sum(scanned_cycles),
             sum(candidates),sum(feasible),sum(buys),sum(sells) FROM history
             WHERE bucket=-1 AND source IN (?,?,?)"""
    since, asof, scanned, cycles, measured, candidates, eligible, buys, sells = (
        db.execute(query, PUBLIC_SOURCES).fetchone()
    )
    mixed = db.execute(
        "SELECT 1 FROM history WHERE bucket=-1 AND source NOT IN (?,?,?) LIMIT 1",
        PUBLIC_SOURCES,
    ).fetchone()
    valid = bool(cycles) and not mixed and state["source"] in PUBLIC_SOURCES
    out = {
        "since": stamp(since) if since is not None else None,
        "asof": stamp(asof) if asof is not None else None,
        "opportunities_since": stamp(scanned) if scanned is not None else None,
        "source": "Libros públicos Kraken · cuenta paper",
        "cycles": cycles or 0,
        "scanned_cycles": measured or 0,
        "decision_count": (cycles or 0) * len(PAIRS),
        "opportunity_count": candidates or 0,
        "tradable_count": eligible or 0,
        "buys": buys or 0,
        "sells": sells or 0,
        "fills": (buys or 0) + (sells or 0),
    }
    for key in ("equity_chf", "capital_chf", "pnl_chf", "fees_chf"):
        out[key] = state[key] if valid else None
    return out
