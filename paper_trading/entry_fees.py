"""Published or stressed per-leg costs for automatic entry screening only."""

import math
from functools import lru_cache

AS_OF = "2026-12-03"
FIAT = frozenset({"CHF", "USD", "EUR", "GBP", "CAD", "JPY", "AUD"})
STABLE = frozenset({"USDT", "USDC", "DAI", "PYUSD", "EURT", "EURC", "TUSD"})


def catalog_fee(venue, item):
    """Keep distinct the Gate percentage and the MEXC fractional commission."""
    if venue == "mexc":
        raw, multiplier = item.get("takerCommission"), 10000
    elif venue == "gate":
        raw, multiplier = item.get("fee"), 100
    else:
        return None
    try:
        bps = float(raw) * multiplier
    except TypeError, ValueError:
        return None
    return bps if math.isfinite(bps) and 0 <= bps < 10000 else None


def kraken_leg(base, quote):
    if base == "USDG":
        return 1, "kraken_usdg_tier1"
    if base in STABLE or (base in FIAT and quote in FIAT):
        return 20, "kraken_stable_base_or_fx_tier1"
    return 80, "kraken_spot_tier1_no_discount"


@lru_cache(maxsize=256)
def _legs(venue, base, quote, quoted_bps, settlement):
    if venue == "kraken":
        primary = kraken_leg(base, quote)
    elif venue == "mexc" and quoted_bps is not None:
        primary = quoted_bps, "mexc_public_symbol_taker"
    elif venue == "gate":
        primary = max(20, quoted_bps or 0), "stress_gate_deprecated_field_floor_20"
    elif venue == "alpaca_iex":
        primary = 10, "stress_us_equity_paper_floor"
    else:
        primary = 40, "stress_no_public_symbol_taker"
    return (
        (primary,) if quote == settlement else (primary, kraken_leg(quote, settlement))
    )


def entry_reserve(row, *, settlement="CHF"):
    return _legs(
        row["venue"], row["base"], row["quote"], row.get("catalog_fee_bps"), settlement
    )


def describe(legs):
    return {
        "schedule_checked": AS_OF,
        "per_side_bps": [b for b, _ in legs],
        "basis": [source for _, source in legs],
    }
