"""Pure USD laboratory. No order transport, account, broker or storage.

Cash is unencumbered cash. The pending debit is isolated until the complete
trade interval is known. A trade-through is a conservative proxy, not a fill
receipt or evidence of real queue priority.
"""
from decimal import Decimal as D, ROUND_FLOOR
import math

from learning import sleeve19 as s
from paper_trading.native_currency import FeePolicy, decimal
from paper_trading.native_valuation import amounts, check_lot

VERSION = "maker22.1"
MAKER = tuple(FeePolicy(D(".004")*n, D(".05")*n, D(0), D(".01")) for n in (1, 2))
GRACE = 180


def new():
    return dict(s.new(), pending=None, unknown=0, wins=0, net="0.00")


def _wait(reason, market=None, signal_id=None):
    return dict(action="wait", reason=reason, market=market, signal_id=signal_id)


def _record(w, event):
    if event["action"] == "sell":
        net = D(event["net"])
        w["wins"] += int(net > 0)
        w["net"] = str(D(w["net"]) + net)
    return event


def _match(pending, tape):
    """Return (first sufficient trade time or None, volume, evidence digest).

    Full interval coverage is asserted by the caller. Malformed, truncated or
    contradictory evidence stays unresolved. Multiple pages can overlap.
    """
    if not isinstance(tape, dict) or tape.get("ok") is not True or not isinstance(tape.get("rows"), list):
        return None
    seen = {}
    through = []
    try:
        for row in tape["rows"]:
            if not isinstance(row, (list, tuple)) or len(row) != 5:
                return None
            at, price, size, side, key = row
            if (type(at) not in (int, float) or not math.isfinite(at) or at <= 0
                    or type(key) is not int or key < 0 or side not in ("b", "s")):
                return None
            item = at, decimal(price,positive=True), decimal(size,positive=True), side
            if key in seen:
                if seen[key] != item:
                    return None
                continue
            seen[key] = item
            if (pending["after"] < at <= pending["until"] and side == "s"
                    and item[1] < D(pending["limit"])):
                through.append((at, key, str(item[1]), str(item[2])))
    except (ValueError, ArithmeticError, TypeError):
        return None
    through.sort()
    total = D(0)
    when = None
    for at, _, _, size in through:
        total += D(size)
        if when is None and total >= D(pending["qty"]):
            when = at
    return when, str(total), s.digest([pending["signal_id"], through])


def _resolve(w, name, decisions, ranks, books, start, end, stress, prints):
    p = w["pending"]
    market, key = p["market"], p["signal_id"]
    if w["unknown"]:
        return _wait("unknown", market, key)
    if start < p["until"]:
        return _wait("pending", market, key)
    deadline = p["until"] + GRACE
    tape = prints.get(market) if isinstance(prints, dict) else None
    received = tape.get("received_at", start) if isinstance(tape, dict) else start
    match = (_match(p, tape) if type(received) in (float, int)
             and p["until"] <= received <= min(start, deadline) else None)
    if match is None:
        if start < deadline:
            return _wait("awaiting_coverage", market, key)
        w.update(unknown=w["unknown"]+1, paused=True, equity=None)
        return _wait("unknown", market, key)
    at, volume, proof = match
    w["pending"] = None
    if at is None:
        cash = str(D(w["cash"]) + D(p["paid"]))
        w.update(cash=cash, equity=cash)
        return dict(_wait("unfilled", market, key), volume=volume, proof=proof)
    # The debit was already reserved. Do not assume price improvement.
    w["position"] = dict(market=market, qty=p["qty"], paid=p["paid"], at=at,
                         signal_id=key, stop=p["stop"], expires=at+300*p["max_bars"])
    buy = dict(action="buy", reason="trade_through", market=market, signal_id=key,
               value=p["paid"], qty=p["qty"], fee=p["fee"], at=at, limit=p["limit"],
               volume=volume, proof=proof)
    # Current quotes must postdate the evidence cut. An unpriced fill is held.
    event = s.tick(w, name, decisions, ranks, books, start, end, stress)
    if event["action"] == "sell":
        return _record(w, dict(event, entry=buy))
    return dict(buy, valuation=event["reason"])


def _reserve(w, market, key, sig, book, end, stress):
    policy, exit_policy = MAKER[int(stress)], s.POLICIES[int(stress)]
    cash = D(w["cash"])
    budget = min(D(15), cash*D(".15"))
    limit, step = D(book["bid"]), D(book["step"])
    qty = ((budget-max(policy.minimum, budget*policy.fraction)-D(".02"))
           /limit/step).to_integral_value(rounding=ROUND_FLOOR)*step
    check_lot(qty, step, book["minimum"])
    if qty > min(D(book["ask_size"]), D(book["bid_size"])):
        return _wait("lot_or_depth", market, key)
    _, gross, fee = amounts("buy", qty*limit, policy, min_notional=book["min_quote"])
    paid = gross + fee
    mark, _ = s.settlement(book, qty, "sell", exit_policy)
    if paid > budget or mark <= paid*D(".97") or cash-paid+mark <= D(w["peak"])*D(".98"):
        return _wait("cost_or_limit", market, key)
    if sig.get("target"):
        _, proceeds, charge = amounts("sell", qty*D(str(sig["target"])), exit_policy,
                                      min_notional=book["min_quote"])
        if proceeds-charge <= paid:
            return _wait("range_cost", market, key)
    p = dict(market=market, signal_id=key, at=end, after=end+2, until=end+37,
             limit=str(limit), qty=str(qty), paid=str(paid), fee=str(fee),
             stop=sig.get("stop"), max_bars=sig["max_bars"])
    w.update(cash=str(cash-paid), pending=p, equity=None)
    return dict(action="reserve", reason="post_only", market=market, signal_id=key,
                value=str(paid), qty=str(qty), limit=str(limit), after=p["after"], until=p["until"])


def tick(w, name, decisions, ranks, books, start, end, stress=False, maker=True, prints=None):
    """One chronological snapshot. The caller supplies fresh closed-bar decisions only once."""
    if name not in s.ARMS or type(stress) is not bool or type(maker) is not bool:
        raise ValueError("invalid strategy")
    if not (math.isfinite(start) and math.isfinite(end) and 0 <= start <= end):
        raise ValueError("invalid clock")
    mode = [name, stress, maker]
    if w.get("mode", mode) != mode or (w["pending"] and w["position"]):
        raise ValueError("incompatible sleeve")
    if start < w.get("through", -1) or end <= w.get("through", -1):
        return _wait("replayed")
    w.update(through=end, mode=mode)
    if w["pending"]:
        return _resolve(w, name, decisions, ranks, books, start, end, stress, prints)
    if w["position"]:
        # Exit protection is independent of entry spread and the five-minute signal clock.
        return _record(w, s.tick(w, name, decisions, ranks, books, start, end, stress))
    if w["paused"] or name == "cash" or (name == "passive" and w["closed"]):
        return _wait("cash")
    eligible = [k for k,v in decisions.items() if k in s.SYMBOLS and v.get(name, {}).get("valid")
                and v[name].get("buy") and (name != "rotation" or ranks.get(None) == k)]
    if not eligible:
        return _wait("no_signal")
    k = min(eligible, key=lambda x:(-decisions[x][name]["score"], x))
    sig, book = decisions[k][name], books.get(k)
    key = s.digest([VERSION, s.VERSION, s.signals.VERSION, mode, k, start, sig])
    if int(start//300) != int(end//300):
        return _wait("expired", k, key)
    if not s.good(book, start, end):
        return _wait("unpriced", k, key)
    try:
        bid, ask = D(book["bid"]), D(book["ask"])
        if ask > bid*D("1.002") or (maker and ask <= bid):
            return _wait("spread", k, key)
        if maker:
            return _reserve(w, k, key, sig, book, end, stress)
        # Preserve the native taker sizing, costs and immediate-loss guard.
        event = s.tick(w, name, {k: decisions[k]}, ranks, books, start, end, stress)
        if event["action"] == "buy":
            w["position"]["signal_id"] = key
        return dict(event, signal_id=key)
    except (ArithmeticError, ValueError, KeyError, TypeError):
        return _wait("lot_or_depth", k, key)
