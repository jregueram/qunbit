"""Long-only spot exposure, reviewed at the first opportunity each UTC week."""

import math
from statistics import fmean


def target(closes):
    """Fraction of portfolio for one market, using completed daily closes in CHF."""
    if len(closes) < 181:
        return None
    prices = closes[-181:]
    if any(not math.isfinite(p) or p <= 0 for p in prices):
        return None
    if prices[-1] <= prices[-91] or prices[-1] <= prices[0]:
        return 0.0
    changes = [b / a - 1 for a, b in zip(prices[-31:-1], prices[-30:])]
    daily_vol = math.sqrt(fmean(r * r for r in changes))
    return min(.10, .002 / max(daily_vol, .01))


def rebalance(current_fraction, target_fraction):
    if target_fraction is None:
        return False
    if target_fraction == 0:
        return current_fraction > 0
    return abs(current_fraction - target_fraction) >= .02
