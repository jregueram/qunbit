"""Public market tasks for the volunteer pool and the HP's comparative analysis."""

from collections import defaultdict
from contextlib import closing
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
import sqlite3
from statistics import correlation
import time

from engines.inference import compute_queue as queue
from paper_trading.v2_market import PAIRS

DIRECTION = "public_direction_5m_v1"
DIRECTION_LEASE = 90
DIRECTION_ATTEMPTS = 3
BAND_BP = 10
TEMPLATE_RESERVE = 160
WINDOW = 86400
DIRECTIONS = ("UP", "FLAT", "DOWN")


def direction(value):
    return "UP" if value > BAND_BP else "DOWN" if value < -BAND_BP else "FLAT"


def forecast_prompt(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("instrument"), str):
        return None
    asset = payload.get("instrument")
    values = payload.get("returns_bp")
    from backend.native_comparisons import is_native,source_for
    native=is_native(payload)
    if ((asset not in PAIRS and not native) or not isinstance(values, list) or not 3 <= len(values) <= 32
            or any(type(v) is not int or abs(v) > 10000 for v in values)):
        return None
    sample = ",".join(str(n) for n in values[-12:])
    market=source_for(asset).split(" OHLC, ")[0]+" "+asset if native else f"Kraken {asset}/CHF"
    return (f"Public {market}. Consecutive 5-minute returns in basis points, oldest first: {sample}. "
            "Forecast the next 5-minute close. UP if its return will exceed +10 bp, DOWN if below -10 bp, "
            "otherwise FLAT. Answer exactly UP, DOWN, or FLAT.")


def offer_forecast(db, pool, payloads, now):
    # One fresh shadow forecast per synchronized interval. Rotate the chosen market.
    eligible = sorted((p for p in payloads if forecast_prompt(p) and 0 <= now - p["end"] < 180),
                      key=lambda p: p["instrument"])
    if not eligible:
        return
    end = max(p["end"] for p in eligible)
    candidates = [p for p in eligible if p["end"] == end]
    from backend.native_comparisons import is_native
    native=all(is_native(p) for p in candidates)
    key = sha256(f"{pool}/{DIRECTION}/{end}{'/native' if native else ''}".encode()).hexdigest()[:32]
    if db.execute("SELECT 1 FROM jobs WHERE id=?", (key,)).fetchone():
        return
    chosen = candidates[int(end // 300) % len(candidates)]
    queue.enqueue(db, pool, DIRECTION, chosen,
                  ttl=max(1, int(end + 300 - now)), job_id=key)


def may_assign(kind, payload, profile):
    from backend.cooperative_compute import KIND
    if not isinstance(payload, dict):
        return False
    if kind == KIND:
        values = payload.get("returns_bp")
        return (isinstance(values, list) and 1 <= len(values) <= 32
                and all(type(v) is int and abs(v) <= 10000 for v in values))
    from backend import history_pool132 as history
    from backend import research_pool as research
    if kind == research.NEWS:
        return profile.get("research_v1") is True and research.news_input(payload.get("rows"))
    if kind==history.KIND:
        return (profile.get("history_v1") is True or profile.get("research_v1") is True) and history.admissible(payload)
    if kind != DIRECTION:
        return False
    prompt = forecast_prompt(payload)
    if not prompt:
        return False
    size = len(prompt.encode("utf-8"))
    # This byte upper bound is for the allowlisted ASCII prompt only. Android
    # must count its full native template locally before launching the model.
    limit, budget = profile.get("max_prompt_bytes"), profile.get("input_token_budget")
    return (type(limit) is int and type(budget) is int and size <= limit
            and size + TEMPLATE_RESERVE <= budget)


def accepted(kind, payload, result):
    from backend.cooperative_compute import KIND, valid_result
    from backend import history_pool132 as history
    from backend import research_pool as research
    if kind == research.NEWS:return research.valid(kind,payload,result)
    if kind==history.KIND:return history.valid(payload,result)
    if kind == KIND:
        return valid_result(kind, payload, result)
    return (kind == DIRECTION and forecast_prompt(payload) is not None and isinstance(result, dict)
            and set(result) == {"direction"} and result["direction"] in DIRECTIONS)


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS pool_market_batches(
        bar_end INTEGER PRIMARY KEY, finished REAL NOT NULL, report TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS pool_forecast_outcomes(
        job TEXT PRIMARY KEY, bar_end REAL NOT NULL, scored REAL NOT NULL, forecast TEXT NOT NULL,
        observed TEXT NOT NULL, persistence TEXT NOT NULL, return_bp INTEGER NOT NULL)""")


def risk_batch(series):
    # Each task is verified against its public input before this reduction.
    length = min(map(len, series.values()))
    aligned = {asset: seq[-length:] for asset, seq in sorted(series.items())}
    pairs = []
    for a, b in combinations(aligned, 2):
        if len(set(aligned[a])) > 1 and len(set(aligned[b])) > 1:
            rho = correlation(aligned[a], aligned[b])
            pairs.append(dict(a=a, b=b, correlation=round(rho, 6)))
    stats = []
    for asset, values in aligned.items():
        equity = peak = 1.0
        drawdown = 0.0
        for value in values:
            equity *= 1 + value / 10000
            peak = max(peak, equity)
            drawdown = max(drawdown, 1 - equity / peak)
        stats.append(dict(asset=asset, return_bp=round((equity-1)*10000),
                          max_drawdown_bp=round(drawdown*10000)))
    return dict(markets=len(aligned), intervals=length, pairs=pairs, market_stats=stats)


def refresh(directory, now):
    from backend.cooperative_compute import KIND, POOL, valid_result
    from backend.native_comparisons import enabled,is_native
    native=enabled(directory)
    with closing(queue.connect(directory)) as db, db:
        schema(db)
        if native:
            db.execute("CREATE TABLE IF NOT EXISTS pool_market_batches_native AS SELECT * FROM pool_market_batches WHERE 0")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS native_batch_key ON pool_market_batches_native(bar_end)")
        batch_table="pool_market_batches_native" if native else "pool_market_batches"
        since = now - WINDOW
        # Late receipts are bounded by their leases. Only the first pass needs
        # a full day of history; still admit outstanding forecasts for scoring.
        previous = db.execute(f"SELECT max(finished) FROM {batch_table}").fetchone()[0]
        pending = db.execute("""SELECT min(finished) FROM jobs j WHERE owner=? AND kind=?
            AND state='completed' AND finished>=? AND NOT EXISTS
            (SELECT 1 FROM pool_forecast_outcomes o WHERE o.job=j.id)""",(POOL,DIRECTION,since)).fetchone()[0]
        scan_from = max(since, min(previous-1800, pending-300 if pending else now)) if previous else since
        rows = db.execute("""SELECT id,payload,result,finished FROM jobs WHERE owner=? AND kind=?
            AND state='completed' AND finished BETWEEN ? AND ? ORDER BY finished,id""", (POOL,KIND,scan_from,now))
        batches = defaultdict(dict)
        for _, raw, encoded, finished in rows:
            p, r = json.loads(raw), json.loads(encoded)
            asset, end = p.get("instrument"), p.get("end")
            if ((is_native(p) if native else asset in PAIRS and p.get("source") == f"Kraken OHLC, {asset}/CHF, 5 min")
                    and type(end) in (int,float) and since <= end <= finished
                    and valid_result(KIND,p,r)):
                batches[end][asset] = p["returns_bp"]
        # Give phone and web workers time to finish in the same window. Freeze
        # the first valid aggregate and record exactly which markets it covers.
        frozen = {r[0] for r in db.execute(f"SELECT bar_end FROM {batch_table} WHERE bar_end>=?", (since,))}
        for end, series in sorted(batches.items()):
            if end in frozen or len(series) < 2 or end > now - 180 or min(map(len,series.values())) < 3:
                continue
            # Compare returns, never absolute USD and USDT prices; keep quote identities.
            data = risk_batch(series)
            if native:data["reference"]="USD/USDT";data["sources"]=sorted(series)
            db.execute(f"INSERT OR IGNORE INTO {batch_table} VALUES(?,?,?)",
                       (end, now, json.dumps(data, allow_nan=False)))
        for key, raw, encoded, finished in db.execute("""SELECT id,payload,result,finished FROM jobs j
                WHERE owner=? AND kind=? AND state='completed' AND finished BETWEEN ? AND ?
                AND NOT EXISTS (SELECT 1 FROM pool_forecast_outcomes o WHERE o.job=j.id)""", (POOL,DIRECTION,since,now)):
            p, response = json.loads(raw), json.loads(encoded)
            end = p.get("end")
            if (native != is_native(p)) or not accepted(DIRECTION,p,response) or type(end) not in (int,float) or not end <= finished < end+300:
                continue
            target = batches.get(end + 300, {}).get(p["instrument"])
            if target:
                db.execute("INSERT OR IGNORE INTO pool_forecast_outcomes VALUES(?,?,?,?,?,?,?)",
                           (key,end,now,response["direction"],direction(target[-1]),direction(p["returns_bp"][-1]),target[-1]))


def snapshot(directory, now=None):
    from backend.cooperative_compute import KIND, POOL
    now = time.time() if now is None else now
    result = dict(as_of=now, window_hours=24, numerical_receipts=0, forecast_receipts=0,
                  scored=0, correct=0, persistence_correct=0, flat_correct=0, cpu_batches=0, latest_cpu=None)
    from backend.native_comparisons import enabled
    native=enabled(directory)
    batch_table="pool_market_batches_native" if native else "pool_market_batches"
    path = Path(directory) / queue.FILE
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "jobs" in tables:
                receipts = dict(db.execute("""SELECT kind,count(*) FROM jobs WHERE owner=? AND kind IN (?,?)
                    AND state='completed' AND finished BETWEEN ? AND ? GROUP BY kind""", (POOL,KIND,DIRECTION,now-WINDOW,now)))
                result.update(numerical_receipts=receipts.get(KIND,0),forecast_receipts=receipts.get(DIRECTION,0))
                by_worker = db.execute("""SELECT CASE WHEN worker='hp' THEN 'hp' WHEN worker LIKE 'android-%' THEN 'owner_android'
                    WHEN worker LIKE 'volunteer-%' OR worker='retired-volunteer' THEN 'community' ELSE 'other' END,
                    count(*) FROM jobs WHERE owner=? AND kind=? AND state='completed' AND finished BETWEEN ? AND ?
                    GROUP BY 1""",(POOL,KIND,now-WINDOW,now))
                result["numerical_by_worker"] = dict(by_worker)
            if batch_table in tables:
                result["cpu_batches"] = db.execute(f"SELECT count(*) FROM {batch_table} WHERE finished BETWEEN ? AND ?",(now-WINDOW,now)).fetchone()[0]
                last = db.execute(f"SELECT bar_end,finished,report FROM {batch_table} WHERE finished<=? ORDER BY bar_end DESC LIMIT 1",(now,)).fetchone()
                if last:
                    result["latest_cpu"] = dict(end=last[0], finished=last[1], **json.loads(last[2]))
            if "pool_forecast_outcomes" in tables:
                counts = db.execute("""SELECT count(*),coalesce(sum(forecast=observed),0),
                    coalesce(sum(persistence=observed),0),coalesce(sum(observed='FLAT'),0)
                    FROM pool_forecast_outcomes WHERE scored BETWEEN ? AND ?""",(now-WINDOW,now)).fetchone()
                result.update(zip(("scored","correct","persistence_correct","flat_correct"), counts))
    registry = Path(directory) / "volunteer-installations.sqlite3"
    result["volunteer_profiles"] = dict(registered=0, recent=0, with_model=0, largest_input=0)
    if registry.is_file():
        with closing(sqlite3.connect(registry.resolve().as_uri()+"?mode=ro", uri=True, timeout=1)) as members:
            tables = {row[0] for row in members.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "devices" in tables:
                result["volunteer_profiles"]["registered"] = members.execute("SELECT count(*) FROM devices").fetchone()[0]
            if {"devices","mobile_capacity_profiles"} <= tables:
                from backend.mobile_capacity import TTL
                sizes = members.execute("""SELECT json_extract(p.body,'$.input_token_budget')
                    FROM mobile_capacity_profiles p JOIN devices d ON p.worker='volunteer-'||d.device
                    WHERE p.observed BETWEEN ? AND ?""",(now-TTL,now))
                budgets = [n if type(n) is int and n>0 else 0 for n, in sizes]
                result["volunteer_profiles"].update(recent=len(budgets),with_model=sum(n>0 for n in budgets),
                                                    largest_input=max(budgets,default=0))
    from engines.quantum.market_pool import market_pool_status
    try:
        result["quantum"] = market_pool_status(directory, now)
    except (OSError, sqlite3.Error, ValueError):
        result["quantum"] = {"state": "unavailable", "completed": None}
    return result
