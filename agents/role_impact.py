"""Prospective, read-only evaluation of the native experts behind the 15m vote.

Neutralise a single soft haircut without reallocating its weight or weakening
any veto. This attributes shadow decisions to committee roles only, never to
the LLM responsible for checking a related observation. Each probe has the
same denomination and lot in both arms. Overlapping probes are not a wallet.
"""
from contextlib import closing
from decimal import Decimal
import math
from pathlib import Path
import sqlite3
import zlib

VERSION = "neutral_soft_effect_v1"
SCHEMA = """
CREATE TABLE IF NOT EXISTS role_probe_receipts (
 version TEXT, commitment TEXT, measured REAL, currency TEXT, digest TEXT,
 eligible TEXT, affected TEXT, delta_micro INTEGER,
 PRIMARY KEY(version,commitment)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS role_probe_time ON role_probe_receipts(version,measured);
CREATE TABLE IF NOT EXISTS role_probe_progress (
 version TEXT PRIMARY KEY, entered REAL, seq INTEGER, invalid INTEGER);
"""


def independent(entry, result):
    """Recompute both historical votes and the original, executable net payoff."""
    from learning.paired15 import decisions, payoff, VERSION as original
    if entry["version"] != original or entry["currency"] not in ("USD", "USDT"):
        raise ValueError("unknown_policy")
    if entry["votes"][1] is None:
        return None
    frozen = decisions(entry, Decimal(entry["quantity"]), Decimal(entry["spent"]), entry["physical"])
    if any(entry.get(k) != v for k, v in frozen.items()):
        raise ValueError("policy_mismatch")
    observed = payoff(entry, result["quote"], result["rules"], result["at"], result["source"])
    if any(result.get(k) != v for k, v in observed.items()):
        raise ValueError("payoff_mismatch")
    committee = entry["committee"]
    roles = committee["source_roles"]
    ids = [r["id"] for r in roles]
    if len(ids) != len(set(ids)) or not all(type(i) is int and 1 <= i <= 40 for i in ids):
        raise ValueError("invalid_role_set")
    for row in roles:
        if (type(row["weight_bps"]) is not int or not 0 <= row["weight_bps"] <= 10000
                or not math.isfinite(row["effect"]) or not 0 <= row["effect"] <= 1
                or type(row["veto"]) is not bool):
            raise ValueError("invalid_contribution")
    if sum(r["weight_bps"] for r in roles) > 10000:
        raise ValueError("overweight")
    def factor(skip=None):
        return round(max(0., 1-sum(r["weight_bps"]/10000*r["effect"] for r in roles if r["id"] != skip)), 6)
    if committee["veto"] or any(r["veto"] for r in roles):
        return None  # removing mandatory controls is never an experiment
    if factor() != frozen["factor"]:
        raise ValueError("unreplayable_factor")
    if not frozen["votes"][0]:
        return None  # classic abstained, so there was no decision to influence
    changed = [r["id"] for r in roles if not frozen["votes"][1]
               and frozen["momentum"]*factor(r["id"]) > frozen["hurdle"]]
    # A marginal effect can be shared by several roles and must not be summed across them.
    return ids, changed, -observed["pnl"][0] if changed else 0


def update(advisory, directory, now, limit=256):
    """Process only final windows. Replays are idempotent and bounded by a cursor."""
    from learning.paired15 import FILE, MAX_LAG, unpack
    path = Path(directory)/FILE
    if not path.is_file():
        return
    advisory.executescript(SCHEMA)
    cursor = advisory.execute("SELECT entered,seq,invalid FROM role_probe_progress WHERE version=?", (VERSION,)).fetchone()
    start, seq, invalid = cursor or (0, 0, 0)
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=.1)) as source:
        if not source.execute("SELECT 1 FROM sqlite_master WHERE name='paired15'").fetchone():
            return
        rows = source.execute("""SELECT entered,rowid,entry,commitment,outcome,digest,measured,currency,market,bar
          FROM paired15 WHERE entered BETWEEN ? AND ? AND (entered>? OR rowid>?)
          AND reread=0 AND measured IS NOT NULL ORDER BY entered,rowid LIMIT ?""",
          (start, now-900-MAX_LAG-10, start, seq, limit)).fetchall()
    if not rows:
        return
    records = []
    for entered, rid, blob, sha, out, digest, measured, currency, market, bar in rows:
        try:
            e, o = unpack(blob, sha), unpack(out, digest)
            if ((e["at"], e["currency"], e["market"], e["bar"]) != (entered, currency, market, bar)
                    or o["parent"] != sha or o["at"] != measured or not entered+900 <= measured <= now):
                raise ValueError("unmatched")
            ablation = independent(e, o)
            if ablation:
                ids, changed, delta = ablation
                records.append((VERSION, sha, measured, currency, digest, ",".join(map(str,ids)),
                                ",".join(map(str,changed)), delta))
        except (ValueError, KeyError, TypeError, IndexError, ArithmeticError, zlib.error):
            invalid += 1
    with advisory:
        advisory.executemany("INSERT OR IGNORE INTO role_probe_receipts VALUES(?,?,?,?,?,?,?,?)", records)
        advisory.execute("INSERT OR REPLACE INTO role_probe_progress VALUES(?,?,?,?)",
                         (VERSION, rows[-1][0], rows[-1][1], invalid))


def scores(db, now):
    """Per-quote smoothed win probability on changed cases. No live voting authority."""
    metrics = {}
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='role_probe_receipts'").fetchone():
        return metrics
    for currency, eligible, affected, delta in db.execute("""SELECT currency,eligible,affected,delta_micro
            FROM role_probe_receipts WHERE version=? AND measured BETWEEN ? AND ?""",
            (VERSION, now-30*86400, now)):
        changed = set(affected.split(","))
        for role in eligible.split(","):
            item = metrics.setdefault(int(role), {}).setdefault(currency,
                     dict(eligible=0,changed=0,helped=0,hurt=0,net_micro=0))
            item["eligible"] += 1
            if role not in changed:
                continue
            item["changed"] += 1
            item["helped"] += delta > 0
            item["hurt"] += delta < 0
            item["net_micro"] += delta
    for roles in metrics.values():
        for item in roles.values():
            n = item["helped"] + item["hurt"]
            item["reputation"] = round((item["helped"]+2)/(n+4), 6) if n else None
            item["mean_contribution"] = round(item["net_micro"]/item["changed"]/1e6, 7) if item["changed"] else None
    return metrics
