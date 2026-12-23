"""Descriptive, paired statistics for independent 5-minute entry probes, never portfolio returns."""
from collections import Counter
from decimal import Decimal as D
import json
import sqlite3
from pathlib import Path

from strategies.intraday import ARMS, STEP, VERSION

REFRESH = 45
LOOKBACK = 7200
_latest = {}


def records(db, epoch, start, end, *, with_vwap=False):
    """Use probes_due including unmeasured exits. Start at a full candle boundary."""
    rows = db.execute("""
        SELECT market,decided,entry,state,measured,json_extract(outcome,'$.received'),
               json_extract(outcome,'$.quantity'),json_extract(outcome,'$.net_profit'),
               CASE WHEN ? THEN json_extract(outcome,'$.vwap') END
        FROM probes WHERE epoch=? AND state IN ('measured','pending','expired',
          'entry_unavailable','exit_depth_unavailable','exit_below_minimum')
          AND due>=? AND due<? AND decided>=? AND decided<?
    """, (with_vwap, epoch, start+STEP, end+STEP, start, end))
    for market,at,entry,*values,vwap in rows:
        data = json.loads(entry)
        if with_vwap:
            data["exit_vwap"] = vwap
        yield (market,at,data,*values)


def result(entry, at, state, measured, received, qty, profit, now):
    if at+STEP > now or (measured is not None and measured > now):
        return "pending", None
    if state == "pending" and now <= at+STEP+30:
        return "pending", None
    try:
        if (state == "measured" and at+STEP <= received <= at+STEP+30 and
                received <= measured <= now and D(qty) == D(entry["quantity"]) > 0):
            bps = D(profit)*10000/D(entry["cost"])
            if bps.is_finite() and abs(bps) < D("1e12"):
                return "measured", bps
    except (ArithmeticError, KeyError, TypeError, ValueError):
        pass
    return "missing", None


def summarize(samples, now):
    groups, seen, skipped = {}, set(), Counter()
    duplicates = 0
    for market,at,entry,state,measured,received,qty,profit in sorted(samples, key=lambda x:x[1]):
        trial = entry.get("intraday") or {}
        if at > now or trial.get("version") != VERSION:
            continue
        if trial.get("skip"):
            skipped[trial["skip"]] += 1
            continue
        if trial["bar"] != int(at//STEP)*STEP or trial["known"] > at:
            skipped["timing"] += 1
            continue
        key = (market,trial["bar"])
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        lane = (market.partition(":")[0], entry["currency"])
        status, net = result(entry,at,state,measured,received,qty,profit,now)
        for arm in ("all", *ARMS):
            if arm != "all" and arm not in trial["tested"]:
                continue
            g = groups.setdefault((*lane,arm),Counter())
            g["tested"] += 1
            if arm != "all" and arm not in trial["signals"]:
                continue
            g["signals"] += 1
            g[status] += 1
            if net is not None:
                g["wins"] += int(net > 0)
                g["stress_wins"] += int(net > 10)
                g["bps"] += net
                g["gain"] += max(0, net)
                g["loss"] += max(0, -net)
    rows = []
    for (venue,ccy,arm),g in groups.items():
        n = g["measured"]
        counts = {k:g[k] for k in ("tested","signals","measured","wins","stress_wins","pending","missing")}
        rows.append(dict(venue=venue, currency=ccy, arm=arm, **counts,
                         mean_bps=round(float(g["bps"]/n),2) if n else None,
                         profit_factor=round(float(g["gain"]/g["loss"]),3) if g["loss"] else None))
    return dict(as_of=now, version=VERSION, horizon_seconds=STEP, execution=False,
                samples=len(seen), duplicates=duplicates, skipped=dict(skipped), rows=rows)


def refresh(directory, db, epoch, now):
    """Called only by the existing probe worker after its pending exits. No HTTP-time reads."""
    start = int((now-LOOKBACK)//STEP)*STEP
    snapshot = summarize(records(db, epoch, start, now), now)
    snapshot["since"] = start
    try:
        from learning.quantum_pairs138 import summary as paired
        snapshot["quantum_pairs138"] = paired(directory, db, epoch, start, now)
    except (ValueError, TypeError, ArithmeticError, KeyError, IndexError, sqlite3.Error, OSError):
        snapshot["quantum_pairs138"] = {"status": "unavailable", "order_authority": False}
    from learning.cost_study import summary
    try:
        snapshot["cost_study"] = summary(db,epoch,start,now)
    except (ValueError, TypeError, ArithmeticError, KeyError, IndexError, sqlite3.Error):
        import logging
        logging.getLogger(__name__).exception("Cost report unavailable")
        snapshot["cost_study"] = None
    from learning.market_study import summary as lots
    try:
        snapshot["market_study"] = lots(db,epoch,start,now)
    except (ValueError, TypeError, ArithmeticError, KeyError, IndexError, sqlite3.Error):
        import logging
        logging.getLogger(__name__).exception("Broker lot report deferred")
    _latest[Path(directory)] = snapshot


def public(directory, now):
    snapshot = _latest.get(Path(directory))
    if snapshot and 0 <= now-snapshot["as_of"] <= REFRESH*3:
        return snapshot
    return None
