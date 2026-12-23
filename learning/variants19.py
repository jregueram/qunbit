"""Frozen, causal shadow signals on closed five-minute bars. No order or file I/O."""
from hashlib import sha256
import math
from statistics import fmean

VERSION = "variants19.1"
STEP = 300
WINDOW = 120
HOLD = {"trend": 24, "fast": 24, "slow": 24, "stochrsi": 24,
        "range": 12, "breakout": 24, "rotation": 72, "regime": 24}
NAMES = tuple(HOLD)


def _number(x):
    if isinstance(x, (bool, str, bytes)):
        raise ValueError("numeric")
    v = float(x)
    if not math.isfinite(v) or abs(v) > 1e100:
        raise ValueError("nonfinite")
    return v


def _series(bars, as_of):
    rows = []
    for row in bars[-WINDOW:]:
        t, p, k = map(_number, row)
        if (t < 0 or t % STEP or k < t or p < 1e-100
                or (rows and t - rows[-1][0] != STEP)):
            raise ValueError("invalid_bars")
        rows.append((t, p, k))
    if not rows:
        raise ValueError("insufficient_bars")
    known = max(x[2] for x in rows)
    at = known if as_of is None else _number(as_of)
    if known > at or at >= rows[-1][0] + STEP:
        raise ValueError("expired_or_future")
    return rows


def _candles(rows, ohlcv):
    if ohlcv is None:
        return None
    candles = []
    for bar, candle in zip(rows, ohlcv[-WINDOW:], strict=True):
        t, o, h, l, c, v = map(_number, candle)
        if (bar[0] != t or bar[1] != c or v < 0
                or not 1e-100 <= l <= min(o, c) <= max(o, c) <= h):
            raise ValueError("invalid_ohlcv")
        candles.append((t, o, h, l, c, v))
    return candles


def _wilder(values, period):
    if len(values) < period:
        return []
    out = [fmean(values[:period])]
    for x in values[period:]:
        out.append((out[-1] * (period - 1) + x) / period)
    return out


def rsi(closes, period=14):
    """First output corresponds to the close after 'period' price changes."""
    changes = [b - a for a, b in zip(closes, closes[1:])]
    gains = _wilder([max(d, 0.) for d in changes], period)
    losses = _wilder([max(-d, 0.) for d in changes], period)
    return [100 * g / (g + l) if g + l else None for g, l in zip(gains, losses)]


def atr(candles, period=14):
    """Full, validated OHLCV only. Never treat a close as a missing high or low."""
    tr = []
    for i, (_, _, high, low, _, _) in enumerate(candles):
        prev = candles[i - 1][4] if i else low
        tr.append(max(high, prev) - min(low, prev))
    values = _wilder(tr, period)
    return values[-1] if values else None


def stochastic(closes, highs, lows, period=14, smooth=3, signal=3):
    """Return ((previous K, D), (current K, D)) on a 0..100 scale."""
    n = len(closes)
    if (n != len(highs) or n != len(lows) or min(period, smooth, signal) < 1
            or n < period + smooth + signal - 1):
        return None
    raw = []
    for end in range(n - smooth - signal + 1, n + 1):
        upper, lower = highs[end - period:end], lows[end - period:end]
        if None in upper or None in lower or closes[end - 1] is None:
            return None
        hi, lo = max(upper), min(lower)
        if not hi > lo:
            return None
        raw.append(100 * (closes[end - 1] - lo) / (hi - lo))
    k = [fmean(raw[i:i + smooth]) for i in range(signal + 1)]
    return ((k[-2], fmean(k[:-1])), (k[-1], fmean(k[1:])))


def _std(values):
    mean = fmean(values)
    return math.sqrt(fmean((v - mean)**2 for v in values))


def _efficiency(prices):
    distance = math.fsum(abs(b - a) for a, b in zip(prices, prices[1:]))
    return abs(prices[-1] - prices[0]) / distance if distance else 0.


def _returns(prices):
    return [math.log(b / a) for a, b in zip(prices, prices[1:])]


def _strength(changes):
    vol = _std(changes)
    if vol <= 1e-12:
        return None
    return math.fsum(changes) / (vol * math.sqrt(len(changes)))


def rotation(candidates, held=None, *, as_of=None):
    """One UTC-hour decision on a synchronous set. None denotes cash.

    The portfolio must confirm a sale before allocating its proceeds. Missing
    data for a held instrument never implies a successful liquidation.
    """
    samples = {}
    for name, bars in candidates.items():
        try:
            rows = _series(bars, as_of)
        except (ValueError, TypeError, ArithmeticError):
            continue
        if len(rows) >= 73:
            changes = _returns([p for _, p, _ in rows[-73:]])
            samples[name] = (rows[-1][0], _strength(changes), changes)
    if not samples:
        return None
    latest = max(v[0] for v in samples.values())
    if latest % 3600:
        return held
    scores = {k: v[1] for k, v in samples.items() if v[0] == latest and v[1] is not None}
    if len(scores) < 2:
        return None
    best = min(scores, key=lambda k: (-scores[k], k))
    if scores[best] <= 0:
        return None
    if held is None or scores.get(held, 0.) <= 0:
        return best
    if scores[best] <= 1.2 * scores[held]:
        return held
    a, b = samples[best][2], samples[held][2]
    ma, mb = fmean(a), fmean(b)
    corr = fmean((x - ma) * (y - mb) for x, y in zip(a, b)) / (_std(a) * _std(b))
    return held if abs(corr) >= .80 else best


def _empty(reason):
    return {key: dict(buy=False, exit=False, valid=False, score=0., reason=reason,
                      max_bars=limit, version=VERSION) for key, limit in HOLD.items()}


def signals(bars, ohlcv=None, *, as_of=None):
    """Causal A–F proposals. The consumer checks portfolio, time, liquidity and costs.

    bars = [(close_timestamp_s, price, known_at_s), ...]. Optional confirmed
    ohlcv = [(close_timestamp_s, open, high, low, close, volume), ...].
    A local rotation buy is only eligibility; selection requires rotation().
    """
    try:
        rows = _series(bars, as_of)
        candles = _candles(rows, ohlcv)
    except (ValueError, TypeError, ArithmeticError):
        return _empty("invalid_or_stale")
    p = [v[1] for v in rows]
    n = len(p)
    if n < 22:
        return _empty("insufficient_history")
    if max(p) == min(p):
        return _empty("flat_series")
    at = rows[-1][0]
    digest = sha256(repr((VERSION, rows, candles)).encode("ascii")).hexdigest()
    result = _empty("insufficient_history")
    for name, record in result.items():
        record.update(bar=at, expires=at + STEP, digest=digest, signal_id=digest + "/" + name)

    def put(key, entry, leave, score, reason, **trace):
        result[key].update(valid=True, buy=bool(entry and not leave), exit=bool(leave),
                           score=float(score), reason=reason, **trace)

    efficiency = _efficiency(p[-21:])
    lateral = efficiency <= .30 and _efficiency(p[-22:-1]) <= .30
    mean = fmean(p[-20:])
    lower = mean - 2 * _std(p[-20:])
    prior_lower = fmean(p[-21:-1]) - 2 * _std(p[-21:-1])
    enter = lateral and p[-2] <= prior_lower and lower < p[-1] < mean
    leave = not lateral or p[-1] >= mean or p[-1] <= lower
    put("range", enter, leave, mean / p[-1] - 1,
        "range_reentry" if enter else "range_exit" if leave else "no_reentry",
        target=mean, lower=lower, lateral=lateral, efficiency=efficiency)
    if n < 25:
        return result

    high = [c[2] for c in candles] if candles else None
    low = [c[3] for c in candles] if candles else None
    atr14 = atr(candles) if candles else None
    stop = max(high[-22:]) - 3 * atr14 if candles else None
    protected = stop is not None and p[-1] <= stop
    slow = fmean(p[-24:])
    rising = slow > fmean(p[-25:-1])
    crossed = p[-2] <= fmean(p[-7:-1]) and p[-1] > fmean(p[-6:])
    invalid = p[-1] <= slow or not rising or protected
    trend = crossed and not invalid
    slope = p[-1] / slow - 1
    put("trend", trend, invalid, slope,
        "trend_exit" if invalid else "trend_recovery" if trend else "no_recovery",
        atr=atr14, stop=stop, slow=slow, fast=fmean(p[-6:]), rising=rising)
    for key in ("fast", "slow", "stochrsi"):
        if key == "stochrsi":
            oscillator = rsi(p)
            pair = stochastic(oscillator, oscillator, oscillator)
        elif candles:
            pair = stochastic(p, high, low, smooth=1 if key == "fast" else 3)
        else:
            result[key]["reason"] = "requires_ohlcv"
            continue
        if pair is None:
            result[key]["reason"] = "oscillator_unavailable"
            continue
        (old_k, old_d), (k, d) = pair
        confirmed = old_k <= old_d and old_k <= 20 < k and k > d
        put(key, trend and confirmed, invalid, slope,
            "trend_exit" if invalid else "confirmed_recovery" if trend and confirmed else "no_confirmation",
            atr=atr14, stop=stop, k=k, d=d, previous_k=old_k, previous_d=old_d)
    if n < 26:
        return result

    changes = _returns(p)
    ceiling = max((high or p)[-21:-1])
    floor = min((low or p)[-11:-1])
    expanding = _std(changes[-5:]) > _std(changes[-25:-5])
    volume_ok = candles[-1][5] > fmean(c[5] for c in candles[-21:-1]) if candles else None
    breakout = p[-1] > ceiling and expanding and volume_ok is not False
    channel_exit = p[-1] <= floor or protected
    put("breakout", breakout, channel_exit, p[-1] / ceiling - 1,
        "channel_exit" if channel_exit else "breakout" if breakout else "no_breakout",
        atr=atr14, stop=stop, expanding=expanding, volume_ok=volume_ok,
        channel="ohlcv" if candles else "close_only", ceiling=ceiling, floor=floor)

    if n >= 73:
        score = _strength(changes[-72:])
        if score is None:
            result["rotation"]["reason"] = "zero_volatility"
        else:
            due = at % 3600 == 0
            put("rotation", due and score > 0, due and score <= 0, score,
                "requires_ranking" if due and score > 0 else "cash" if due else "between_reviews",
                requires_ranking=True)

    source = "cash"
    if lateral:
        source = "range"
    elif efficiency >= .50 and p[-1] > p[-21]:
        source = "breakout" if breakout else "trend"
    if source == "cash":
        put("regime", False, True, 0., "cash", source=source, efficiency=efficiency)
    else:
        selected = result[source]
        put("regime", selected["buy"], selected["exit"], selected["score"], selected["reason"],
            source=source, efficiency=efficiency, max_bars=selected["max_bars"],
            target=selected.get("target"), stop=selected.get("stop"), atr=selected.get("atr"))
    return result
