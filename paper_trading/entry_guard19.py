"""Hypothetical veto only. Neither portfolio targets nor execution capabilities are inputs."""
from decimal import Decimal as D
from statistics import stdev

VERSION = "liquidity_cost_noise_v1"


def prior_noise(series):
    # Estimate ordinary 5-minute noise BEFORE the signal bar. Separately record
    # the last move so a breakout cannot redefine its own historical baseline.
    if len(series) < 32:
        raise ValueError("short history")
    prices = [D(str(p)) for _, p, _ in series[-32:]]
    if not all(p.is_finite() and p > 0 for p in prices):
        raise ValueError("bad close")
    returns = [b / a - 1 for a, b in zip(prices, prices[1:])]
    return stdev(returns[:-1]), returns[-1]


def check(study, series, qty, currency, now):
    report = dict(version=VERSION, at=now, execution_authority=False,
                  reason="entry_guard_unverified")
    try:
        if (study.get("status") not in ("shadow", "top_only") or study.get("version") != "entry_friction_v1"
                or study.get("currency") != currency or study.get("at") != now
                or D(study["quantity"]) != qty or not qty > 0):
            return report
        cost = D(study["normal_cost_fraction"])
        margin = D(study["remaining_return"]) - 2 * cost
        room = D(study["stop_distance_fraction"])
        cover = D(study["best_bid_unspent"]) / qty
        noise, move = prior_noise(series)
        if (not all(n.is_finite() for n in (margin, room, cost, cover, move, noise))
                or min(cost, cover) < 0 or D(study["stressed_net_margin_fraction"]) != margin):
            return report
        failures = [name for name, veto in (
            ("entry_thin_bid", cover < 1),
            ("entry_stressed_cost", margin <= 0),
            ("entry_noise_stop", noise >= room),
        ) if veto]
        report.update(reason=failures[0] if failures else None, blockers=failures,
                      bid_cover=str(cover), prior_sigma=str(noise), signal_return=str(move),
                      stop_room=str(room), stressed_margin=str(margin))
    except (ArithmeticError, ValueError, TypeError, KeyError):
        pass
    return report
