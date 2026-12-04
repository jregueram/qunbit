"""Causal five-minute histories. Subsecond book events never advance these windows."""

import json
import math

from paper_trading.v2_market import BAR_SECONDS, OHLC_SOURCE, PAIRS
from paper_trading.v2_opportunities import WINDOWS
from paper_trading.v2_stream import PUBLIC_SOURCES

SCHEMA = """
CREATE TABLE IF NOT EXISTS strategy_bars(
    source TEXT NOT NULL,closed_at INTEGER NOT NULL,asset TEXT NOT NULL,price TEXT NOT NULL,
    known_at REAL NOT NULL,PRIMARY KEY(source,closed_at,asset)
) WITHOUT ROWID;
"""


def store(db, source, histories, known_at):
    rows = []
    for asset, series in histories.items():
        if asset not in PAIRS:
            continue
        for end, price in series:
            if (
                not isinstance(end, (int, float))
                or not math.isfinite(end)
                or end <= 0
                or end % BAR_SECONDS
                or end > known_at
            ):
                continue
            value = float(price)
            if not math.isfinite(value) or not 0 < value <= 10**12:
                raise ValueError("Cierre de vela inválido")
            rows.append((source, int(end), asset, str(price), known_at))
    # Keep the first published, locally observed version of each close for replay.
    db.executemany("INSERT OR IGNORE INTO strategy_bars VALUES(?,?,?,?,?)", rows)
    return max((r[1] for r in rows), default=0)


def migrate(db):
    if db.execute("SELECT 1 FROM stats_migrations WHERE version=3").fetchone():
        return
    # Legacy seeds were fetched before the first cycle. Retained cycles provide
    # a conservative upper bound for reception. Never synthesize OHLC from ticks.
    first = db.execute("SELECT at,source FROM cycles ORDER BY id LIMIT 1").fetchone()
    if first:
        source = OHLC_SOURCE if first["source"] in PUBLIC_SOURCES else first["source"]
        old = {
            r["asset"]: json.loads(r["history"])
            for r in db.execute("SELECT * FROM seed")
        }
        store(db, source, old, first["at"])
    db.execute("INSERT INTO stats_migrations VALUES(3)")


def windows(db, source, cutoff, *, count=max(WINDOWS)):
    # One grace interval of 30 seconds for the latest finalized candle to arrive.
    latest = int(cutoff // BAR_SECONDS) * BAR_SECONDS
    rows = db.execute(
        """SELECT asset,closed_at,price,known_at FROM strategy_bars
        WHERE source=? AND closed_at BETWEEN ? AND ? AND known_at<=? ORDER BY closed_at""",
        (source, latest - count * BAR_SECONDS, latest, cutoff),
    )
    histories = {asset: [] for asset in PAIRS}
    for asset, closed_at, price, known_at in rows:
        series = histories[asset]
        if series and series[-1][0] + BAR_SECONDS != closed_at:
            series.clear()
        series.append((closed_at, float(price), known_at))
    return {
        a: s[-count:] if s and cutoff - s[-1][0] < BAR_SECONDS + 30 else []
        for a, s in histories.items()
    }
