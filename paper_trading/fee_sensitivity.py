"""Reprice the fees of a fixed set of paper fills; trades and cash remain as booked."""

import math
from decimal import Decimal

from paper_trading.entry_fees import describe, entry_reserve
from paper_trading.v2_market import PAIRS
from paper_trading.v2_sizing import reserved_fee_cents
from paper_trading.v2_stream import PUBLIC_SOURCES

CHF_CROSSES = {f"Kraken {quote}CHF": quote for quote in ("USD", "EUR", "GBP", "USDC", "USDT")}


def fee_scenario(receipt, gross_cents):
    base = receipt.get("asset")
    key = receipt.get("market_key") or ""
    source = receipt.get("source") or ""
    if source in PUBLIC_SOURCES and base in PAIRS and key in ("", "kraken:" + PAIRS[base]):
        venue, quote = "kraken", "CHF"
    else:
        venue, _, pair = key.partition(":")
        if not pair or not base or venue not in ("kraken", "gate", "mexc", "alpaca_iex"):
            return None
        quote = receipt.get("quote_currency")
        if not quote:
            parts = source.split(" × ")
            if parts[0] != f"{venue} · {pair}":
                return None
            if receipt.get("fx_book") and len(parts) == 2:
                quote = CHF_CROSSES.get(parts[1])
            elif not receipt.get("fx_book") and len(parts) == 1 and pair.endswith("CHF"):
                quote = "CHF"
        if not quote or (quote != "CHF") != bool(receipt.get("fx_book")):
            return None
    legs = 1 if quote == "CHF" else 2
    if receipt.get("execution_legs", legs) != legs:
        return None
    schedule = receipt.get("cost_schedule")
    recorded = schedule is not None
    if not recorded:
        schedule = describe(entry_reserve({"base":base, "quote":quote, "venue":venue}))
    if not isinstance(schedule, dict):
        return None
    rates, basis = schedule.get("per_side_bps"), schedule.get("basis")
    if (not isinstance(rates, list) or not isinstance(basis, list)
            or len(rates) != legs or len(basis) != legs or not schedule.get("schedule_checked")
            or any(type(x) not in (int, float) or not math.isfinite(x) or not 0 <= x < 10000 for x in rates)
            or not all(isinstance(x, str) and x for x in basis)):
        return None
    modeled = reserved_fee_cents(gross_cents, rates)
    return {**schedule, "origin": "recorded_at_fill" if recorded else "reconstructed_scenario",
            "fee_chf": float(Decimal(modeled) / 100), "fee_cents": modeled}
