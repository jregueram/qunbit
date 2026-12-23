"""Frozen long-only challengers on closed 5-minute bars. No order interface."""
from decimal import Decimal as D
from hashlib import sha256
import json
import math

VERSION = "intraday-127.1"
WINDOW = 20
STEP = 300
ARMS = ("momentum", "reversion", "breakout", "pullback", "pressure")


def rms(values):
    return math.sqrt(sum(x*x for x in values)/len(values))


def evaluate(bars, at):
    """Use only the last contiguous window known at decision time, never sort or fill gaps."""
    if len(bars) < WINDOW or not math.isfinite(at) or at <= 0:
        return None
    recent = [(float(t), float(p), float(k)) for t,p,k in bars[-WINDOW:]]
    closed = int(at//STEP)*STEP
    for i,(t,p,k) in enumerate(reversed(recent)):
        if not (t == closed-i*STEP and 0 < t <= k <= at and math.isfinite(p) and p > 0):
            return None
    prices = [v[1] for v in recent]
    logs = [math.log(p) for p in prices]
    changes = [b-a for a,b in zip(logs, logs[1:])]
    # Twelve baseline changes, six immediately before the final observation, then the trigger.
    base = rms(changes[:12])
    quiet = rms(changes[12:-1])
    move = logs[-1]-logs[-7]
    last = changes[-1]
    reference = logs[:-2]
    mean = sum(reference)/len(reference)
    sigma = rms([x-mean for x in reference])
    flags = {
        "momentum": (base > 0 and move > 1.5*math.sqrt(6)*base and last > 0
                     and sum(x > 0 for x in changes[-6:]) >= 4),
        "reversion": (sigma > 1e-12 and logs[-2] <= mean-1.5*sigma
                      and last > 0 and logs[-1] < mean),
        "breakout": (base > 0 and quiet <= .7*base and last > base
                     and prices[-1] > max(prices[-13:-1])),
        "pullback": (logs[-3]-logs[-15] > math.sqrt(12)*base
                     and changes[-2] < 0 and last > 0 and logs[-1] < logs[-3]
                     and logs[-2] > mean),
    }
    digest = sha256(json.dumps(recent, separators=(",",":")).encode()).hexdigest()
    return dict(version=VERSION, bar=closed, known=max(k for _,_,k in recent),
                digest=digest, tested=list(flags), signals=[a for a in flags if flags[a]],
                move_bps=round(move*10000, 3), rms_bps=round(base*10000, 3))


def capture(row, bars, book, entry, at):
    """Share the exact entry probe. Check a full immediate exit before freezing the arms."""
    from paper_trading.native_l2_depth88 import consume
    from learning.discard_followup import proceeds

    def missing(reason):
        return {"version": VERSION, "skip": reason}

    try:
        if entry.get("error") or "cost" not in entry:
            return missing("entry")
        if (row["market_key"], row["venue"], row["quote"], row["base"]) != (
                book.market, book.venue, book.currency, book.base):
            return missing("identity")
        if entry["currency"] != book.currency or entry["at"] != at or entry["seen"] != book.received:
            return missing("snapshot")
        if row.get("session_end") and at+STEP+30 >= row["session_end"]:
            return missing("session_end")
        trial = evaluate(bars, at)
        if not trial or book.received < trial["bar"]:
            return missing("bars")
        quantity = D(entry["quantity"])
        raw, _ = consume(book, "sell", quantity, at)
        if raw < D(str(row["min_quote"])):
            return missing("exit_minimum")
        value = proceeds(raw, D(entry["rate"]))
        cost = D(entry["cost"])
        if not 0 < value <= cost:
            return missing("invalid_cost")
        b, a = book.bids[0], book.asks[0]
        spread = (a.price-b.price)*2/(a.price+b.price)
        imbalance = (b.quantity-a.quantity)/(b.quantity+a.quantity)
        trial.update(hurdle_bps=round(float(10000*(1-value/cost)), 2),
                     spread_bps=round(float(10000*spread), 2),
                     imbalance=round(float(imbalance), 5))
        # One snapshot of displayed size, not event flow. Never infer it in a replay.
        if min(b.at, a.at) >= max(at-10, trial["bar"]) and book.venue in ("gate","kraken","mexc","alpaca_iex"):
            trial["tested"].append("pressure")
            if imbalance >= D(".5") and 0 < spread <= D(".001") and bars[-1][1] > bars[-2][1]:
                trial["signals"].append("pressure")
        return trial
    except (ValueError, KeyError, TypeError, IndexError, ArithmeticError):
        return missing("invalid_book_or_bars")
