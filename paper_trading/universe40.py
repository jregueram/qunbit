"""Read-only owner discovery fallback. Never produces an order or a price."""
import math


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def fresh_peer(catalog, now, replaced, funded, skip, last, cooldown, cash_short):
    """Return one fresh research row from the same funded spot route, or None.

    The caller owns slot selection. It must protect exits, deadlines, pending
    work and specialist slots, and call only for an already deferred revisit.
    The normal forecast, risk, sizing, book and execution gates still apply.
    """
    from backend.markets import market_status
    if (not isinstance(replaced, dict) or not _finite(now)
            or not hasattr(catalog, "lock") or not hasattr(catalog, "by_key")):
        return None
    venue, quote = replaced.get("venue"), replaced.get("quote")
    if (venue not in ("kraken", "mexc", "gate") or quote not in ("USD", "USDT")
            or (venue, quote) not in funded):
        return None
    bar = int(now // 300) * 300
    with catalog.lock:
        items = tuple(catalog.by_key.items())
    best = None
    for key, row in items:
        if (key in skip or key == replaced.get("market_key")
                or key in ("kraken:USDTZUSD", "kraken:ZEURZUSD")
                or not isinstance(row, dict) or row.get("market_key") != key
                or row.get("venue") != venue or row.get("quote") != quote
                or row.get("manual_available") is not True or not row.get("base")
                or row.get("base") == replaced.get("base")
                or last.get(key, -1) >= bar or cooldown.get(key, 0) > now):
            continue
        status = market_status(row, now)
        if status not in ("candidate", "below_cost"):
            continue
        bid, ask = row.get("bid"), row.get("ask")
        spread, volume = row.get("spread_bps"), row.get("quote_volume_24h")
        elapsed = row.get("comparison_s")
        source, received = row.get("source_at"), row.get("received_at")
        if (not all(_finite(v) for v in (bid, ask, spread, volume, elapsed, source, received))
                or not 0 < bid <= ask or not 0 <= spread <= 75 or volume < 50000
                or not 5 <= elapsed <= 90 or not 0 <= now-source < 90
                or not 0 <= now-received < 90):
            continue
        # An unobserved positive snapshot goes first. For peers of equal
        # direction, prefer the longest wait and then the more liquid book.
        rank = (not (status == "candidate" and row.get("research_signal") == "buy"),
                last.get(key, -1), spread, -volume, key)
        if best is not None and best[0] <= rank:
            continue
        try:
            if cash_short(row):
                continue
        except (ValueError, TypeError, KeyError, ArithmeticError):
            continue
        best = (rank, row)
    if best is None:
        return None
    row = dict(best[1])
    if row["status"] == "below_cost":
        row["research_only_screen"] = True
    return row
