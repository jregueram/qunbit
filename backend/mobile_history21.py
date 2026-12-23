"""Read-only source jobs. Android supplied the analogues, never moments or orders.

The feature receipt and its immutable queue parent must still agree when counted.
The derived job is an independent offer, not evidence of remote completion.
The HP's fallback has its own accounting and never counts as mobile compute.
"""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import time

from backend import cluster_compute, compute_orchestrator as orch
from backend import cooperative_compute as public, history_pool132 as history, research_pool
from engines.inference import compute_queue as queue
from scripts import risk_kernel


VERSION = "android_analogues_v1"
WINDOW = 300
MAX_AGE = 600
SCHEMA = """
CREATE TABLE IF NOT EXISTS mobile_history21(
    job TEXT PRIMARY KEY, worker TEXT NOT NULL, finished REAL NOT NULL,
    at REAL NOT NULL, proof TEXT, feature TEXT, derived TEXT, reason TEXT,
    payload TEXT, answer TEXT, CHECK(finished<=at)
);
CREATE INDEX IF NOT EXISTS mobile_history21_at ON mobile_history21(at);
"""


def _prepare(row, now):
    """Legacy jobs had only sampled checks. Fully verify every consumed answer."""
    from backend.compute_lab import transform
    local = row["worker"] == "hp"
    if not ((local or re.fullmatch(r"android-[a-f0-9]{64}", row["worker"]))
            and row["created"] <= row["finished"] <= now
            and row["finished"] < min(row["expires"], row["lease_until"])
            and row["attempts"] >= 1):
        raise ValueError("lease")
    p, answer = json.loads(row["payload"]), json.loads(row["result"])
    if (not isinstance(p, dict) or set(p) != {"returns_bp", "instrument", "end"} or not history.admissible(p)
            or not isinstance(answer, dict)
            or set(answer) != ({"starts", "moments"} if local else {"starts"})):
        raise ValueError("shape")
    instrument, end = p["instrument"], p["end"]
    if (not re.fullmatch(r"(?:gate|mexc|kraken):[a-zA-Z0-9_.-]{1,45}USDT?", instrument)
            or len(instrument.partition(":")[2]) > 48
            or type(end) is not int or not 0 < end <= row["created"]
            or not 0 <= now-end < MAX_AGE):
        raise ValueError("instrument or timestamp")
    values = p["returns_bp"]
    if (not isinstance(answer["starts"], list) or not all(type(i) is int for i in answer["starts"])
            or answer["starts"] != history.nearest(values)):
        raise ValueError("unverified analogue")
    # Do not amend the answer or assign the ZBook's statistics to Android.
    moments = [[sum(values[-n:]), sum(v*v for v in values[-n:])] for n in research_pool.WINDOWS]
    if local and orch.encode(answer["moments"]) != orch.encode(moments):
        raise ValueError("unverified moments")
    feature = transform(history.KIND, p, dict(starts=answer["starts"], moments=moments))
    if not feature:
        raise ValueError("empty analogue")
    feature.update(version=VERSION, starts="ZBook" if local else "Android", moments="ZBook", verified_by="ZBook",
                   authority=False, gross_before_costs=True)
    return p, feature, orch.proof(row)


def _offer(root, job, p, now):
    from backend.compute_lab import anonymous
    if len(p["returns_bp"]) < 96:
        return None
    scope = "USDT" if p["instrument"].endswith("USDT") else "USD"
    child = anonymous(root, job, dict(task="regime", rows=p["returns_bp"]), scope, now)
    if child != orch.digest([risk_kernel.KIND, job])[:32]:
        raise ValueError("derived job")
    # INSERT OR IGNORE can also encounter a stale or mismatched parent.
    path = (Path(root)/cluster_compute.DB).resolve()
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.5)) as db:
        if not db.execute("SELECT 1 FROM derived WHERE job=? AND parent=? AND scope=?",
                          (child, job, scope)).fetchone():
            raise ValueError("derived parent")
    return child


def consume(root, now, limit=80):
    """Return new, validated mobile feature receipts only. Safe after retries/restarts."""
    path = Path(root)/queue.FILE
    if not path.is_file():
        return 0
    with closing(sqlite3.connect(path, timeout=.5)) as db:
        db.row_factory = sqlite3.Row
        db.executescript(SCHEMA)
        rows = db.execute("""SELECT id,kind,payload,result,worker,created,finished,lease_until,expires,attempts
            FROM jobs j WHERE owner=? AND kind=? AND state='completed'
            AND finished BETWEEN ? AND ? AND (worker GLOB 'android-*' OR worker='hp')
            AND NOT EXISTS (SELECT 1 FROM mobile_history21 m WHERE m.job=j.id)
            ORDER BY finished,id LIMIT ?""",
            (public.POOL, history.KIND, now-MAX_AGE, now, min(80, max(0, int(limit))))).fetchall()
        count = 0
        for row in rows:
            feature = proof = child = reason = None
            try:
                p, feature, proof = _prepare(row, now)
                # No queue lock across the independent idempotent offer. An interrupted
                # attempt is relinked to the same job on the next pass.
                child = _offer(root, row["id"], p, now)
            except (ValueError, TypeError, KeyError, OverflowError, IndexError):
                reason = "invalid_or_stale"
            with db:
                changed = db.execute("""INSERT OR IGNORE INTO mobile_history21
                    SELECT id,worker,finished,?,?,?,?,?,payload,result FROM jobs
                    WHERE id=? AND owner=? AND kind=? AND state='completed' AND worker=?
                    AND finished=? AND payload=? AND result IS ?""",
                    (now, proof, orch.encode(feature) if not reason else None, child, reason,
                     row["id"], public.POOL, history.KIND, row["worker"], row["finished"],
                     row["payload"], row["result"])).rowcount
            count += int(changed == 1 and not reason and row["worker"] != "hp")
        return count


def _names(root):
    # Only fixed display labels may leave the lookup. User-provided names, IDs,
    # owner names and worker digests are never included in the report.
    names = {"samsung sm-s942b": "Samsung S26", "xiaomi 23043rp34g": "Xiaomi Pad 6",
             "redmi 25028rn03y": "Redmi A5"}
    path = (Path(root)/"qwen-devices.sqlite3").resolve()
    if not path.is_file():
        return {}
    try:
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.25)) as db:
            return {public.android_id(owner, device): names[name.casefold()]
                    for owner, device, name in db.execute("SELECT owner,device,name FROM android_versions")
                    if isinstance(device,str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}",device)
                    and isinstance(name,str) and name.casefold() in names}
    except sqlite3.Error:
        return {}


def _empty():
    return dict(consumed_5m=0, derived_5m=0, consumed_24h=0, derived_24h=0, last_at=None,
                historical_mean_bp_24h=None, vol_bp_24h=None)


def panel(root, now=None):
    now = time.time() if now is None else now
    out = dict(version=VERSION, authority=False, gross_before_costs=True, window_s=WINDOW,
               devices=[], local=_empty(), **_empty())
    path = (Path(root)/queue.FILE).resolve()
    if not path.is_file():
        return out
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.5)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mobile_history21'").fetchone():
            return out
        rows = db.execute("""SELECT m.worker,sum(m.at>=?),sum(m.at>=? AND m.derived IS NOT NULL),
            count(*),count(m.derived),max(m.at),avg(json_extract(feature,'$.historical_mean_bp')),
            avg(json_extract(feature,'$.vol_bp'))
            FROM mobile_history21 m CROSS JOIN jobs j ON j.id=m.job AND j.owner=? AND j.kind=?
            AND j.worker=m.worker AND j.finished=m.finished AND j.state='completed'
            AND j.payload=m.payload AND j.result=m.answer
            WHERE m.at BETWEEN ? AND ? AND m.reason IS NULL AND m.feature IS NOT NULL
            AND m.proof IS NOT NULL GROUP BY m.worker ORDER BY m.worker""",
            (now-WINDOW, now-WINDOW, public.POOL, history.KIND, now-86400, now)).fetchall()
    names = _names(root)
    for worker, recent, offered, day, total, latest, mean, vol in rows:
        item = dict(consumed_5m=recent, derived_5m=offered, consumed_24h=day, derived_24h=total,
                    last_at=latest, historical_mean_bp_24h=mean, vol_bp_24h=vol)
        if worker == "hp":
            out["local"] = item
            continue
        item["name"] = names.get(worker, f"Android {len(out['devices'])+1}")
        out["devices"].append(item)
        for key in ("historical_mean_bp_24h", "vol_bp_24h"):
            previous = out["consumed_24h"]
            out[key] = ((out[key] or 0)*previous + item[key]*day) / (previous+day)
        for key in ("consumed_5m", "derived_5m", "consumed_24h", "derived_24h"):
            out[key] += item[key]
        out["last_at"] = max(out["last_at"] or latest, latest)
    return out
