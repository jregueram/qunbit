"""Private IEX observations for shadow research. Never an official close or a fill."""
from contextlib import closing
from datetime import datetime
from itertools import groupby
import json
import math
from pathlib import Path
import re
import sqlite3
from zoneinfo import ZoneInfo

from backend.alpaca_paper99 import SYMBOLS

_SESSIONS = 110
_NY = ZoneInfo("America/New_York")
_HORIZONS = frozenset((900, 1800, 3600))
# The primary key is (market, bar, horizon). Seek backwards by session instead
# of sorting the entire journal. Do not select predictions, labels or outcomes.
_QUERY = """
SELECT bar,horizon,frozen,target,
       CASE WHEN typeof(receipt)='text' AND length(receipt)<=2048 AND json_valid(receipt)
            THEN CASE WHEN json_extract(receipt,'$.observed_at')=frozen
                       AND json_extract(receipt,'$.training_through')=bar
                      THEN receipt END END
FROM forecasts INDEXED BY sqlite_autoindex_forecasts_1
WHERE market=? AND bar>0 AND bar<=? AND frozen<=?
ORDER BY bar DESC LIMIT 235
"""


def _unique(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("duplicate receipt keys")
    return obj


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _bar(rows, now):
    """v95 commits 3 forecasts from the same 40–64 regular-session bars."""
    seen = set()
    evidence = set()
    for bar, horizon, recorded, target, raw in rows:
        if (type(bar) is not int or bar % 300 or horizon not in _HORIZONS
                or horizon in seen or target != bar + horizon
                or not _finite(recorded) or not bar <= recorded <= now
                or recorded >= bar + 300 or raw is None):
            return None
        seen.add(horizon)
        r = json.loads(raw, object_pairs_hook=_unique)
        price = r["entry_close"]
        samples = r["training_samples"]
        digest = r["input_sha256"]
        if (r["kind"] != "mature_label_ridge_research_v95" or r["authority"] is not False
                or r["quote_currency"] != "USD" or r["training_through"] != bar
                or r["observed_at"] != recorded or not _finite(price) or price <= 0
                or type(samples) is not int or not re.fullmatch("[0-9a-f]{64}", digest)):
            return None
        # Only the digest is retained. Check agreement, not a fictitious
        # recomputation from unavailable original five-minute input arrays.
        evidence.add((recorded, float(price), digest, samples + horizon // 300 + 3))
    if seen != _HORIZONS or len(evidence) != 1:
        return None
    recorded, price, _, count = evidence.pop()
    local = datetime.fromtimestamp(bar, _NY)
    minute = local.hour * 60 + local.minute
    if (local.weekday() >= 5 or not 40 <= count <= 64
            or not 570 + count * 5 <= minute < 960):
        return None
    return local.date().isoformat(), bar, recorded, price


def _history(db, now, symbol):
    result = []
    upper = int(now)
    for _ in range(_SESSIONS):
        day = None
        with closing(db.execute(_QUERY, ("alpaca_iex:" + symbol, upper, now))) as cursor:
            for bar, rows in groupby(cursor, key=lambda row: row[0]):
                if type(bar) is not int:
                    return []
                if day is None:
                    # All regular New York bars share the UTC calendar date.
                    day = bar // 86400
                if bar // 86400 != day:
                    break
                try:
                    mark = _bar(rows, now)
                except (KeyError, TypeError, ValueError, OverflowError, OSError, RecursionError):
                    mark = None
                if mark is not None:
                    result.append(mark)
                    break
        if day is None:
            break
        upper = day * 86400 - 1
    return result[::-1]


def marks(directory, now, symbols):
    """Latest available 5m bar per US session, as known at now, oldest first.

    The existing IEX collector verifies the trading calendar and regular hours.
    Missing or contradictory bars stay missing. No forward fill, no network.
    """
    if isinstance(symbols, str):
        symbols = (symbols,)
    result = {s: [] for s in symbols if isinstance(s, str) and s in SYMBOLS}
    if not result or not _finite(now) or not 0 < now < 253402300800:
        return result
    folder = Path(directory) / "alpaca-research99"
    path = folder / "native-horizons-v95.sqlite3"
    try:
        if folder.is_symlink() or path.is_symlink() or not path.is_file():
            return result
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=.1)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            return {s: _history(db, now, s) for s in result}
    except (OSError, sqlite3.Error):
        return result
