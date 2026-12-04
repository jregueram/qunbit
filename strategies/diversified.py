"""Portfolio weights in CHF from weekly closes, with an eight-state allocation objective."""

from itertools import pairwise
from math import fsum, isfinite, log
from statistics import fmean

ASSETS = ("BTC", "ETH", "PAXG")
LIMITS = (0.10, 0.10, 0.30)
WINDOW = 40
WEEK = 7 * 86400
MODEL = "chf-diversified-40w-v1"
LEGS = (1, 1, 2)
BASE_FRICTION = .006


def allocation_problem(history, current_weights):
    """Use one common, complete 40-week interval in CHF, BTC is the low-order bit."""
    if len(current_weights) != len(ASSETS) or any(
        not isfinite(w) or not 0 <= w <= 1 for w in current_weights
    ) or sum(current_weights) > 1.0000001:
        raise ValueError("Invalid spot portfolio weights")
    prices = []
    for asset in ASSETS:
        series = list(history[asset][-WINDOW:])
        if len(series) != WINDOW or any(not isfinite(p) or p <= 0 for p in series):
            raise ValueError("Forty positive common weekly CHF closes required")
        prices.append(series)
    allowed = [p[-1] > fmean(p) for p in prices]
    targets = [cap if on else 0.0 for cap, on in zip(LIMITS, allowed, strict=True)]
    returns = [[log(b / a) for a, b in pairwise(p)] for p in prices]
    states, feasible, raw = [], [], []
    for i in range(8):
        weights = [cap if i & (1 << j) else 0.0 for j, cap in enumerate(LIMITS)]
        feasible.append(all(w == 0 or on for w, on in zip(weights, allowed, strict=True)))
        states.append(weights)
        sample = [fsum(w * r for w, r in zip(weights, week, strict=True)) for week in zip(*returns, strict=True)]
        mean = fmean(sample)
        variance = fsum((r - mean) ** 2 for r in sample) / (len(sample) - 1)
        turnover = fsum(abs(new - old) * ((1 + BASE_FRICTION) ** legs - 1)
                        for new, old, legs in zip(weights, current_weights, LEGS, strict=True))
        raw.append(-4 * mean + 6 * variance + turnover)
    lo, hi = min(raw), max(raw)
    span = max(hi - lo, 1e-8)
    # Affine scaling preserves the feasible minimizer and controls phase magnitudes.
    energies = [(v - lo) / span if ok else 1.25 + (v - lo) / span
                for v, ok in zip(raw, feasible, strict=True)]
    exact = min(range(8), key=lambda i: (energies[i], i))
    return dict(model=MODEL, assets=list(ASSETS), allowed=allowed, targets=targets,
                feasible=feasible, weights_by_state=states, energies=energies,
                exact_state=exact, exact_weights=states[exact],
                four_week_objective=raw)
