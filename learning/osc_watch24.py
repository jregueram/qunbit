"""Passive oscillator observations. No quotes, portfolio, or order capability."""
from contextlib import closing
from hashlib import sha256
import math
from pathlib import Path
import sqlite3
import zlib

from learning import limit_watch22 as source
from learning import osc24 as osc


FILE = "osc24.sqlite3"
INTERVAL = 300
SCHEMA = """
CREATE TABLE IF NOT EXISTS cohort(
    version TEXT PRIMARY KEY, opened REAL NOT NULL, code TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS signals(
    bar INTEGER PRIMARY KEY, slot INTEGER UNIQUE NOT NULL, at REAL NOT NULL,
    source_digest TEXT UNIQUE NOT NULL, digest TEXT UNIQUE NOT NULL, body BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS health(
    id INTEGER PRIMARY KEY CHECK(id=1), checked REAL NOT NULL, status TEXT NOT NULL);
"""


class Rejected(ValueError):
    pass


def require(ok, status):
    if not ok:
        raise Rejected(status)


def number(x):
    return type(x) in (float, int) and math.isfinite(x)


def signature():
    return source.base.digest({p.name:sha256(p.read_bytes()).hexdigest()
                               for p in map(Path, (__file__, osc.__file__))})


def read(path):
    return sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=.3)


def observation(path, bar, opened, now):
    # Maker22 only collects bars in minute 1. Later slots contain marks only.
    slot = bar // 60 + 1
    require(path.is_file(), "missing_source")
    require(slot >= int(opened // 60) and opened < bar+118, "before_start")
    require(now >= bar+65, "waiting_bar")
    with closing(read(path)) as db:
        db.execute("BEGIN")
        version, first, code = db.execute("SELECT version,opened,code FROM cohort").fetchone()
        require(version == source.VERSION and code == source.signature(), "source_version")
        row = db.execute("SELECT parent,digest,body FROM observations WHERE slot=?", (slot,)).fetchone()
        require(row, "missing_bar" if now >= bar+180 else "waiting_source")
        prev = db.execute("SELECT digest FROM observations WHERE slot<? ORDER BY slot DESC LIMIT 1",
                          (slot,)).fetchone()
    parent, digest, body = row
    require(parent == (prev[0] if prev else ""), "source_chain")
    try:
        obs = source.paired15.unpack(body, digest)
    except (ValueError, zlib.error, TypeError) as exc:
        raise Rejected("source_digest") from exc
    require(obs["version"] == version and obs["slot"] == slot and obs["bar"] == bar
            and obs["parent"] == parent, "source_identity")
    at, cut, end = obs["at"], obs["cut"], obs["end"]
    require(all(number(x) for x in (at, cut, end, first))
            and first <= at <= cut <= end <= now < bar+INTERVAL
            and 65 <= at-bar < 118, "source_time")
    require(at > opened, "before_start")
    required = set(source.base.SYMBOLS)
    require(set(obs["samples"]) == required, "incomplete_samples")
    return obs, digest


def decide(obs):
    bar = obs["bar"]
    results = {}
    for symbol in source.base.SYMBOLS:
        sample = obs["samples"][symbol]
        rows = sample["ohlcv"]
        require(number(sample["known"]) and obs["at"] <= sample["known"] <= obs["cut"],
                "sample_time")
        require(len(rows) == 120, "history_length")
        for i, row in enumerate(rows):
            require(len(row) == 6 and all(number(x) for x in row)
                    and row[0] == bar-(119-i)*INTERVAL
                    and 0 < row[3] <= min(row[1], row[4]) <= max(row[1], row[4]) <= row[2]
                    and row[5] >= 0, "invalid_candle")
        try:
            result = osc.decide(rows, bar, INTERVAL, symbol)
        except ValueError as exc:
            raise Rejected("indicator_error") from exc
        require(set(result) == set(osc.NAMES), "indicator_names")
        for entry in result.values():
            require(entry["version"] == osc.VERSION and entry["bar"] == bar
                    and all(type(entry[k]) is bool for k in ("valid", "buy", "exit"))
                    and (entry["valid"] or not (entry["buy"] or entry["exit"]))
                    and not (entry["buy"] and entry["exit"]) and number(entry["score"])
                    and isinstance(entry["digest"], str) and len(entry["digest"]) == 64,
                    "indicator_identity")
        results[symbol] = result
    return results


def append(db, root, opened, code, now):
    bar = int(now // INTERVAL)*INTERVAL
    obs, digest = observation(root/source.FILE, bar, opened, now)
    existing = db.execute("SELECT source_digest FROM signals WHERE bar=?", (bar,)).fetchone()
    if existing:
        require(existing[0] == digest, "source_changed")
        return False
    item = dict(version=osc.VERSION, opened=opened, code=code, bar=bar, at=now,
                execution_authority=False, source_version=source.VERSION, source_digest=digest,
                slot=obs["slot"], source_end=obs["end"],
                samples_digest=source.base.digest(obs["samples"]), signals=decide(obs))
    payload, sha = source.paired15.pack(item)
    db.execute("INSERT INTO signals VALUES (?,?,?,?,?,?)",
               (bar, obs["slot"], now, digest, sha, payload))
    return True


def tick(root, now):
    """One attempt. True only when this call committed a new complete bar."""
    require(number(now) and now > 0, "clock")
    path = Path(root)
    with closing(sqlite3.connect(path/FILE, timeout=.4)) as db, db:
        db.executescript(SCHEMA)
        code = signature()
        db.execute("INSERT OR IGNORE INTO cohort VALUES(?,?,?)", (osc.VERSION, now, code))
        version, opened, original = db.execute("SELECT * FROM cohort").fetchone()
        if version != osc.VERSION or original != code:
            return False  # Never append or replace health for a different cohort.
        last = db.execute("SELECT checked FROM health").fetchone()
        if last and now < last[0]:
            return False
        accepted = False
        try:
            accepted = append(db, path, opened, code, now)
            status = "ready"
        except Rejected as exc:
            status = str(exc)
        except (ValueError, KeyError, ArithmeticError, TypeError, IndexError, AttributeError):
            status = "invalid_record"
        except sqlite3.OperationalError:
            status = "unavailable"
        db.execute("INSERT OR REPLACE INTO health VALUES(1,?,?)", (now, status))
        return accepted


def panel(root):
    path = Path(root)/FILE
    report = dict(version=osc.VERSION, ticks=0, execution_authority=False,
                  at=None, bar=None, signals={}, valid=0, buys=0, exits=0, current=False, status="waiting")
    if not path.is_file():
        return report
    try:
        with closing(read(path)) as db:
            db.execute("BEGIN")
            version, opened, code = db.execute("SELECT * FROM cohort").fetchone()
            require(version == osc.VERSION and code == signature(), "code_changed")
            checked, status = db.execute("SELECT checked,status FROM health").fetchone()
            count = db.execute("SELECT count(*) FROM signals").fetchone()[0]
            row = db.execute("SELECT * FROM signals ORDER BY bar DESC LIMIT 1").fetchone()
        report.update(opened=opened, checked=checked, status=status, ticks=count)
        if row:
            bar, slot, at, digest, sha, body = row
            item = source.paired15.unpack(body, sha)
            require(item["bar"] == bar and item["slot"] == slot and item["at"] == at
                    and item["source_digest"] == digest and item["code"] == code
                    and item["opened"] == opened and item["version"] == version
                    and item["execution_authority"] is False, "record_mismatch")
            entries = [e for group in item["signals"].values() for e in group.values() if e["valid"]]
            report.update(bar=bar, at=at, signals=item["signals"], valid=len(entries),
                          current=status == "ready" and bar <= at <= checked < bar+INTERVAL,
                          buys=sum(e["buy"] for e in entries), exits=sum(e["exit"] for e in entries))
    except (ValueError, TypeError, AttributeError, KeyError, zlib.error, sqlite3.Error):
        report.update(status="unavailable")
    return report
