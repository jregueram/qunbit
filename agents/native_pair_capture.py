"""Passive Gate/MEXC public L2 sampling for the owner-only shadow review.

No wallet reads, execution, price cache mutation, network timing samples or
provider credentials. The scheduler only keeps a single previous observation.
"""
from copy import deepcopy
from decimal import Decimal as D, ROUND_CEILING
import threading
import time

from agents import native_market_evidence as evidence

INTERVAL = 30
# Known spot instruments, deterministic priority independent of price or spread.
BASES = ("BTC", "ETH", "SOL", "XRP", "ADA", "LINK")
BUDGET = D("10")  # USDT research ticket, not a wallet balance or an order.


def _rows(catalog, now):
    reference = getattr(catalog, "native_reference", None) or catalog.lookup
    for base in BASES:
        pair = []
        for venue, symbol in (("gate", base+"_USDT"), ("mexc", base+"USDT")):
            key = venue+":"+symbol
            row = reference(key, now)
            if not row or row.get("manual_available") is not True:
                break
            if tuple(row.get(k) for k in ("venue", "market_key", "market_id", "base", "quote")) != (
                    venue, key, symbol, base, "USDT"):
                break
            try:
                if (row.get("status") in ("closed", "reference", "clock_skew")
                        or not 0 <= now-evidence._epoch(row["catalog_observed_at"]) < 21600
                        or not 0 <= evidence._number(row["catalog_fee_bps"]) < 10000
                        or any(evidence._number(row[k]) <= 0 for k in ("quantity_step", "min_quantity", "min_quote"))):
                    break
            except evidence.BAD:
                break
            pair.append(dict(row))
        if len(pair) == 2:
            return pair
    return []


def _public(url, params):
    # Isolate these extra reads from the production latency/failure profile
    # and connection pool. fetch_l2 fixes the endpoint, parser and time checks.
    from paper_trading.market_orders import request_json
    return request_json(url, params)


def _capture(catalog, minimum, clock=time.time, transport=_public):
    from paper_trading.native_l2_depth88 import fetch_l2
    from paper_trading.native_signal_pipeline import policy_for

    rows = _rows(catalog, clock())
    if not rows:
        return []
    result = []
    for row in rows:
        depth = fetch_l2(row, fetch=transport, clock=clock)
        now = clock()
        top = depth.top(now)
        policy = policy_for({"fee_minima": {"USDT": minimum}}, row, None, now, operational=True)
        policy.validate()
        step = D(str(row["quantity_step"]))
        reserve = max(policy.minimum, BUDGET*policy.fraction).quantize(policy.increment, rounding=ROUND_CEILING)
        capacity = (BUDGET-reserve)/(top.ask*(1+policy.slippage))
        quantity = (min(capacity, top.bid_size, top.ask_size)//step)*step
        if quantity <= 0:
            return []
        result.append(dict(market=row["market_key"], base=row["base"], currency="USDT",
                           catalog_at=row["catalog_observed_at"], catalog_fee_bps=row["catalog_fee_bps"],
                           step=str(step), min_quantity=str(row["min_quantity"]), min_notional=str(row["min_quote"]),
                           quantity=str(quantity), fee_fraction=str(policy.fraction), minimum_fee=str(policy.minimum),
                           slippage=str(policy.slippage), increment=str(policy.increment),
                           **{k: str(getattr(top, k)) for k in evidence.BOOK}))
    at = clock()
    for row in result:
        row["at"] = at
    # Retain no partial pair or mismatched lot, even after a network failure.
    return evidence._verified_pair(result, at)


class _Sampler:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = False
        self.due = 0.
        self.previous = None

    def _background(self, catalog, minimum):
        try:
            result = _capture(catalog, minimum, clock=getattr(catalog, "clock", time.time))
            if result:
                with self.lock:
                    self.previous = (catalog, minimum, result)
        except Exception:
            # A failed public read is an abstention. Never retry in this tick.
            pass
        finally:
            with self.lock:
                self.active = False

    def snapshot(self, catalog, plan, now):
        try:
            now = evidence._epoch(now)
            minimum = evidence._number(plan["fee_minima"]["USDT"])
            if minimum < 0:
                return []
        except evidence.BAD:
            return []
        with self.lock:
            previous = self.previous
            tick = time.monotonic()
            launch = not self.active and tick >= self.due
            if launch:
                self.active, self.due = True, tick + INTERVAL
        if launch:
            try:
                threading.Thread(name="native-pair-shadow", daemon=True, target=self._background,
                                 args=(catalog, minimum)).start()
            except RuntimeError:
                with self.lock:
                    self.active = False
        if previous and previous[0] is catalog and previous[1] == minimum:
            rows = previous[2]
            if all(max(float(r["bid_at"]), float(r["ask_at"])) <= float(r["received_at"]) <= r["at"] <= now
                   and now-min(float(r["bid_at"]), float(r["ask_at"])) <= 60
                   and now-r["catalog_at"] < 21600 for r in rows):
                return deepcopy(rows)
        return []


_sampler = _Sampler()


def snapshot(catalog, plan, now):
    """Return only a previous pair sealed before now. Never wait for network I/O."""
    return _sampler.snapshot(catalog, plan, now)
