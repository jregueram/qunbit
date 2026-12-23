"""One-sided correction for unvalidated owner-paper opening forecasts only."""
import math

from learning.quote_forecast138 import project


def correct(points, quote, raw, now):
    """Bound a positive next-close forecast, in fractions of the last close.

    The caller uses the same 52..142 closed observations as forecast_worker.
    Keep the final signal return out of the historical ceiling. It is already
    both the last regression label and part of every live price feature.
    """
    n = min(120, len(points) - 22)
    if not (30 <= n and math.isfinite(raw) and raw > 0):
        raise ValueError("invalid forecast")
    bar, close = points[-1]
    bid_at, ask_at, seen = quote["bid_at"], quote["ask_at"], quote["observed_at"]
    if not (bar % 300 == 0 and bar <= now < bar+300
            and max(bar, now-60) <= min(bid_at, ask_at) <= max(bid_at, ask_at) <= seen <= now
            and all(math.isfinite(p) and p > 0 for _, p in points)
            and all(b[0]-a[0] == 300 for a,b in zip(points,points[1:]))):
        raise ValueError("invalid period or book")
    prior = points[-n-1:-1]
    ceiling = max(0., max(b[1]/a[1]-1 for a,b in zip(prior,prior[1:])))
    views = project(close, quote["bid"], quote["ask"], raw)
    if not math.isfinite(ceiling):
        raise ValueError("invalid support")
    used = max(0., min(raw, views["anchor"], ceiling))
    return dict(version="bounded_open_29", raw=raw, used=used, anchor=views["anchor"],
                midpoint_return=views["midpoint"], prior_max=ceiling, prior_count=n-1,
                prior_end=prior[-1][0], bar=bar, observed=seen)
