"""Next-close estimates and bounded owner-paper sizing. No order interface."""
import math

VERSION = "quote_anchor_138.1"
STEP = 300


def project(close, bid, ask, base):
    """Fractional returns from the same closed price, not gains from a buy."""
    if not all(math.isfinite(x) for x in (close, bid, ask, base)):
        raise ValueError("nonfinite input")
    if not (close > 0 and 0 < bid <= ask and base > -1):
        raise ValueError("invalid input")
    midpoint = (bid / 2 + ask / 2) / close - 1
    # Fixed after chronological validation. Remaining 1/8 weight is no change.
    anchor = 0.75 * midpoint + 0.125 * base
    if not math.isfinite(midpoint) or min(anchor, midpoint) <= -1:
        raise ValueError("invalid projection")
    return dict(base=base, midpoint=midpoint, anchor=anchor, flat=0.0)



def entry_budget(signal, bar, close, book, now, fee):
    """Owner paper only. Bound exposure on disagreement, never expand it."""
    try:
        if (signal["method"] != "ridge_pqfm_cpu" or signal["source_at"] != bar
                or not bar <= now < bar+STEP or bar % STEP
                or not max(bar, now-60) <= min(book.bid_at, book.ask_at)
                or not max(book.bid_at, book.ask_at) <= book.received_at <= now
                or not min(book.bid_size, book.ask_size) > 0):
            return None
        digest = signal["input_digest"]
        if not isinstance(digest,str) or len(digest)!=64 or any(c not in "0123456789abcdef" for c in digest):
            return None
        classical = float(signal["forecast"]["classical_prediction"])
        bid, ask = float(book.bid), float(book.ask)
        # The 138 sizing comparison always uses the original model output.
        # Do not project an already anchored opening forecast a second time.
        raw = (signal.get("entry_calibration29") or {}).get("raw", signal["forecast_used"])
        views = project(float(close), bid, ask, float(raw))
        mid = views["midpoint"]
        # Preliminary floor. The full lot, depth, fees and risk checks follow.
        hurdle = 1.25*(2*float(fee)+(ask-bid)/(bid/2+ask/2))
        if not (math.isfinite(classical) and classical > -1 and math.isfinite(hurdle) and 0 <= fee < 1):
            return None
        remaining = {k:min(v, (v-mid)/(1+mid)) for k,v in
                     (("classical",classical),("anchor",views["anchor"]))}
        if not all(map(math.isfinite,remaining.values())):
            return None
        weak = [k for k,v in remaining.items() if v <= hurdle]
        return dict(version=VERSION, input_digest=digest, bar=bar, observed=book.received_at,
                    remaining=remaining, hurdle=hurdle, below_floor=weak,
                    factor=1.0-len(weak)/8, physical_qpu=False)
    except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
        return None


def adjust_entry(side, scope, operational, signal, series, book, now, fee, weight, target):
    if not operational or scope != "owner" or side != "buy" or target <= weight or not series:
        return target, None
    bar, close, known = series[-1]
    if not bar <= known <= now:
        return target, None
    trace = entry_budget(signal,bar,close,book,now,fee)
    if trace is None:
        return target, None
    reduced = min(target, weight+(target-weight)*trace["factor"])
    return reduced, dict(trace, before_target=target, after_target=reduced)


def observe(bars, depth, result, now):
    """Capture after the owner has decided. Ignore missing or stale inputs."""
    try:
        bar, close, known = bars[-1]
        if not (math.isfinite(now) and bar % STEP == 0 and bar <= known <= now < bar+STEP
                and bar-bars[-2][0] == STEP):
            return None
        signal = result.get("forecast") or {}
        if signal.get("source_at") == bar and signal.get("method") == "ridge_pqfm_cpu":
            mean = (signal.get("entry_calibration29") or {}).get("raw", signal["forecast_used"])
            digest = signal["input_digest"]
        else:
            evidence = result["decision"]["evidence"]["native_forecast"]
            if (evidence["model_method"] != "ridge_pqfm_cpu" or
                    evidence["entry_reference"]["closed_at"] != bar):
                return None
            trace = evidence.get("allocation_trace") or {}
            mean = (trace.get("entry_calibration29") or {}).get("raw", evidence["mean"])
            digest = evidence["model_input_digest"]
        if not isinstance(digest, str) or len(digest) != 64:
            return None
        bid, ask = depth.bids[0], depth.asks[0]
        if not (max(bar, now-60) <= min(bid.at, ask.at) <= max(bid.at, ask.at)
                <= depth.received <= now and min(bid.quantity, ask.quantity) > 0):
            return None
        prices = project(float(close), float(bid.price), float(ask.price), float(mean))
        return dict(version=VERSION, bar=bar, at=now, due=bar+STEP, close=float(close),
                    input_digest=digest, bid=str(bid.price), ask=str(ask.price),
                    observed=depth.received, returns=prices, order_authority=False)
    except (ValueError, KeyError, TypeError, ArithmeticError, IndexError, AttributeError):
        return None
