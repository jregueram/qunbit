"""Priority for a single optional owner-paper scan. No signal or order authority."""
from decimal import Decimal as D
import math

from backend.markets import market_status


def finite(x):
    return type(x) in (float, int) and math.isfinite(x)


def trajectory(row):
    """Use rates recorded over successive snapshots, not projected profit."""
    batch = row.get("batch_model")
    if not isinstance(batch, dict) or batch.get("unit") != "bps_per_second":
        return None
    changes = batch.get("changes")
    if not isinstance(changes, list) or not 6 <= len(changes) <= 24:
        return None
    x = changes[-6:]
    if not all(finite(v) and abs(v) < 10000 for v in x):
        return None
    # A single impulse, even if huge, cannot carry the other observations.
    if sum(v > 0 for v in x) < 3 or x[-1] < 0 or sum(x[-2:]) <= 0:
        return None
    trimmed = sum(x) - max(x)
    if trimmed <= 0 or sum(x[:4]) <= 0:
        return None
    # Reject isolated late jumps and excessive reversals. Compare speeds in
    # a common 30s unit rather than assuming identical snapshot intervals.
    if max(x) > 3 * trimmed or sum(x) < .5 * sum(abs(v) for v in x):
        return None
    return 30 * trimmed


def usable(key, row, now, funded, absent, bases, last, cooldown, bar):
    from paper_trading.entry_search40 import comparable
    if (key in absent or not comparable(row) or key != row["market_key"]
            or (row["venue"], row["quote"]) not in funded
            or row["base"] in bases or cooldown.get(key, 0) > now
            or last.get(key, -1) >= bar):
        return False
    keys = ("bid", "ask", "spread_bps", "source_at", "received_at",
            "comparison_s", "expires_at", "quote_volume_24h")
    if not all(finite(row.get(k)) for k in keys):
        return False
    if not (0 < row["bid"] <= row["ask"] and 0 <= row["spread_bps"] <= 75
            and 0 <= now-row["source_at"] < 60 and 0 <= now-row["received_at"] < 60
            and 5 <= row["comparison_s"] <= 90 and row["quote_volume_24h"] >= 50000
            and market_status(row, now) in ("candidate", "below_cost")):
        return False
    implied = 20000 * (row["ask"]-row["bid"])/(row["ask"]+row["bid"])
    return abs(row["spread_bps"]-implied) <= .1


def leader(catalog, now, funded, rows, skip, last, cooldown, cash_short, minima):
    """Prefer a second independent move in a low-cost liquid book across venues."""
    from paper_trading.entry_search40 import floor
    if not hasattr(catalog, "by_key") or not hasattr(catalog, "lock"):
        return None
    with catalog.lock:
        items = tuple(catalog.by_key.items())
    bar = int(now//300)*300
    bases = {r.get("base") for r in rows.values() if isinstance(r, dict)}
    best = None
    for key, row in items:
        try:
            if not usable(key, row, now, funded, skip, bases, last, cooldown, bar):
                continue
            speed = trajectory(row)
            if speed is None:
                continue
            # Two identical reference amounts per venue penalise minimum fees.
            # No suggested notional is passed to the model or to execution.
            floor_fee = minima.get(row["quote"], ".05")
            small = floor(row, D("10"), floor_fee)
            large = floor(row, D("20"), floor_fee)
            if not (finite(small) and finite(large) and 0 < large < 300):
                continue
            barrier = (small + large) / 2
            ratio = speed / barrier
            if ratio < .10 or cash_short(row):
                continue
            # Count the most recent advance against the cost budget. A fast
            # spike is less useful for discovery than several smaller moves.
            latest = row["batch_model"]["changes"][-1] * row["comparison_s"]
            if latest >= barrier:
                continue
            priority = min(ratio, 2.) * (1-latest/barrier)
            rank = (-priority, row["spread_bps"], -row["quote_volume_24h"], key)
            if best is None or rank < best[0]:
                best = (rank, row, speed, small, large, latest)
        except (TypeError, ValueError, ArithmeticError, KeyError, AttributeError):
            continue
    if best is None:
        return None
    rank, row, speed, small, large, latest = best
    picked = dict(row)
    if row["status"] == "below_cost":
        picked["research_only_screen"] = True
    picked["search40"] = dict(kind="persistent_move42", execution_authority=False,
        screened_at=now, bar=bar, age_s=round(now-bar, 3), source_at=row["source_at"],
        pressure_bps=round(speed, 4), latest_bps=round(latest, 4),
        small_cost_bps=round(small, 4), large_cost_bps=round(large, 4),
        rank_score=round(-rank[0], 6))
    return picked


def watch(strategy, row, result, now):
    """Remember late missed moves for one new observation at the next close."""
    from paper_trading.entry_search40 import comparable
    bar = int(now//300)*300
    if not hasattr(strategy, "early_watch42"):
        strategy.early_watch42 = {}
    queue = strategy.early_watch42
    while queue and (next(iter(queue.values()))[0]+60 <= now or len(queue) > 16):
        queue.pop(next(iter(queue)))
    if (not comparable(row) or row.get("search40") or result.get("side") != "buy"
            or result.get("status") != "native_no_feasible_order"
            or result.get("reason") != "entry_forecast_below_net_cost"
            or (result.get("forecast") or {}).get("source_at") != bar or now-bar < 180):
        return
    try:
        screen = result["screen"]
        x = screen["allocation_trace"]["entry_cost40"]
        remaining = D(str(screen["entry_reference"]["remaining_return"]))
        cost = D(x["roundtrip_usd"])
        paid = D(x["debit_usd"])
        if (x["status"] != "priced" or x["currency"] != row["quote"]
                or not remaining.is_finite() or remaining > 0
                or not D(0) < cost < paid*D(".02") or paid > 25):
            return
        queue[row["market_key"]] = (bar+300, row["base"], row["venue"], row["quote"])
        while len(queue) > 16:
            queue.pop(next(iter(queue)))
    except (TypeError, KeyError, ValueError, ArithmeticError):
        return


def revisit(strategy, catalog, now, funded, rows, skip, last, cooldown, cash_short):
    """New bar and independent timestamp, never recycle the previous signal."""
    queue = getattr(strategy, "early_watch42", {})
    bar = int(now//300)*300
    bases = {r.get("base") for r in rows.values() if isinstance(r, dict)}
    for key, (due, base, venue, currency) in list(queue.items()):
        if now >= due+60 or last.get(key, -1) >= due:
            queue.pop(key, None)
            continue
        if bar != due or key in skip:
            continue
        row = catalog.lookup(key, now)
        if (not usable(key, row, now, funded, skip, bases, last, cooldown, bar)
                or (row["base"], row["venue"], row["quote"]) != (base, venue, currency)
                or min(row["source_at"],row["received_at"]) < bar or cash_short(row)):
            continue
        queue.pop(key, None)
        picked = dict(row)
        if row["status"] == "below_cost":
            picked["research_only_screen"] = True
        picked["search40"] = dict(kind="new_bar42", execution_authority=False,
            bar=bar, screened_at=now, age_s=round(now-bar,3), source_at=row["source_at"])
        return picked
    return None
