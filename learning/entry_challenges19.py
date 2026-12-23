"""Prospectively frozen 15-minute comparisons. Independent tickets, no order API."""
from decimal import Decimal as D
import zlib
from learning.native_combinations import ballot

VERSION = "paired_entry_filters_v1"
NAMES = ("momentum", "liquid", "trend", "breakout", "pullback", "cash")
LIMIT = 512


def freeze(e):
    bars = e["closed_bars"]
    if e["votes"][0] is None or len(bars) < 32:
        return None
    prices = [b[1] for b in bars[-32:]]
    votes = ballot(prices)
    if not votes:
        return None
    q = e["quote"]
    bid, ask = D(q["bid"]), D(q["ask"])
    qty = D(e["quantity"])
    liquid = (bid <= ask <= bid * D("1.002")
              and min(D(q["bid_size"]), D(q["ask_size"])) >= 3 * qty
              and all(abs(D(str(b))-D(str(a))) <= D(".02") * D(str(a))
                      for a,b in zip(prices[-4:-1], prices[-3:])))
    classic = e["votes"][0]
    filtered = classic and liquid
    # No additive votes and no increase in the lot. The pullback arm uses
    # the same initial loss guard, replacing the positive momentum test.
    return dict(version=VERSION, votes=dict(
        momentum=classic, liquid=filtered, trend=filtered and votes["trend"],
        breakout=filtered and votes["breakout"],
        pullback=e["initial_guard"] and liquid and votes["pullback"], cash=False))


def summary(db, now):
    from learning.paired15 import MAX_LAG, unpack, payoff
    groups = {}
    invalid = 0
    rows = db.execute("""SELECT market,currency,entered,due,entry,commitment,measured,outcome,digest
        FROM paired15 WHERE reread=0 AND entered BETWEEN ? AND ?
        ORDER BY entered DESC,market LIMIT ?""",(now-86400,now-900-MAX_LAG,LIMIT))
    for market, currency, entered, due, blob, sha, measured, raw, digest in rows:
        try:
            e = unpack(blob,sha)
            study = e.get("challenges")
            if not study or study.get("version") != VERSION:
                continue
            if (study != freeze(e) or e["at"] != entered or due != entered+900
                    or (market,currency) != (e["market"],e["currency"])
                    or not entered <= e["frozen_at"] <= entered+10):
                raise ValueError("bad_entry")
            lane = groups.setdefault(currency,dict(mature=0, priced=0,
                models={k:dict(trades=0,wins=0,net=0) for k in NAMES}))
            lane["mature"] += 1
            if measured is None:
                continue
            out = unpack(raw,digest)
            if (out.pop("parent") != sha or measured != out["at"] or measured > now
                    or payoff(e,out["quote"],out["rules"],measured,out["source"]) != out):
                raise ValueError("bad_exit")
            net = D(out["proceeds"])-D(e["spent"])
            lane["priced"] += 1
            for name, buy in study["votes"].items():
                if buy:
                    m = lane["models"][name]
                    m["trades"] += 1
                    m["wins"] += int(net>0)
                    m["net"] += net
        except (ValueError,KeyError,TypeError,ArithmeticError,zlib.error):
            invalid += 1
    for lane in groups.values():
        for m in lane["models"].values():
            m["net"] = float(m["net"]) if lane["priced"] else None
    return dict(version=VERSION, limit=LIMIT, invalid=invalid, lanes=groups, execution_authority=False)
