"""Observed BTC/CHF and BTC/EUR converted at the observed executable EUR/CHF side."""

import json
import math
from datetime import datetime

BITSTAMP_BOOK = "https://www.bitstamp.net/api/v2/order_book/btceur/?group=1"
MAX_AGE = 60
MAX_SKEW = 15
FEE = 0.001  # Same illustrative fee per leg; actual account tiers are unknown.


def parse(raw):
    p = json.loads(raw)
    bid, bid_size = map(float, p["bids"][0])
    ask, ask_size = map(float, p["asks"][0])
    at = (
        float(p["microtimestamp"]) / 1e6
        if p.get("microtimestamp")
        else float(p["timestamp"])
    )
    if (
        not all(math.isfinite(x) and x > 0 for x in (bid, bid_size, ask, ask_size, at))
        or bid > ask
    ):
        raise ValueError("Libro Bitstamp inválido")
    return dict(bid=bid, ask=ask, bid_size=bid_size, ask_size=ask_size, at=at)


def observed(books, source, record, at):
    result = []
    btc = books.get("BTC")
    if not btc or not 0 <= btc["age_s"] <= MAX_AGE:
        return result
    result.append(
        dict(
            asset="BTC",
            venue="Kraken BTC/CHF" if "kraken" in source.lower() else source,
            bid=btc["bid"],
            ask=btc["ask"],
            fee=FEE,
            sell_fee=FEE,
        )
    )
    eur = books.get("EUR")
    if not record or not eur or not 0 <= eur["age_s"] <= MAX_AGE:
        return result
    now = datetime.fromisoformat(at).timestamp()
    b = record["data"]
    times = [
        datetime.fromisoformat(q[k]).timestamp()
        for q in (btc, eur)
        for k in ("ask_at", "bid_at")
        if q.get(k)
    ]
    times.append(b["at"])
    if (
        not b["at"] <= record["timestamp"] <= now
        or now - min(times) > MAX_AGE
        or max(times) > now
        or max(times) - min(times) > MAX_SKEW
    ):
        return result
    result.append(
        dict(
            asset="BTC",
            venue="Bitstamp BTC/EUR · Kraken EUR/CHF",
            bid=b["bid"] * eur["bid"],
            ask=b["ask"] * eur["ask"],
            fee=(1 + FEE) ** 2 - 1,
            sell_fee=1 - (1 - FEE) ** 2,
        )
    )
    return result
