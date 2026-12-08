"""Expanding-window strategy selection and delayed simulated fills at daily references."""

import math
import random
from statistics import mean


def simulate(prices, start, windows, capital, commission=0.25, friction_bps=4.0):
    """windows: one lookback per reference. 0 = buy-and-hold; None = cash."""
    if not windows or start < 1 or start + len(windows) > len(prices):
        raise ValueError("Ventana de evaluación inválida")
    if (
        not math.isfinite(capital)
        or capital <= 0
        or not math.isfinite(commission)
        or commission < 0
        or not math.isfinite(friction_bps)
        or not 0 <= friction_bps < 10000
    ):
        raise ValueError("Parámetros de coste o capital inválidos")
    if any(not math.isfinite(p) or p <= 0 for p in prices):
        raise ValueError("Serie de precios inválida")
    cash, units, peak = capital, 0.0, capital
    costs, traded, drawdown = 0.0, 0.0, 0.0
    fills, equity = 0, [capital]
    fraction = friction_bps / 10000
    for offset, window in enumerate(windows):
        t = start + offset
        if window is not None and (window < 0 or t <= window):
            raise ValueError("Historia insuficiente para calcular la señal")
        # A signal generated at day's close may only enter at the following reference.
        enter = window == 0 or (
            window is not None and prices[t - 1] > prices[t - 1 - window]
        )
        if offset == len(windows) - 1:
            enter = False  # Close simulated exposure before comparing cash proceeds.
        mid = prices[t]
        if enter and not units and cash > commission:
            units = (cash - commission) / (mid * (1 + fraction))
            traded += units * mid
            costs += commission + units * mid * fraction
            cash = 0.0
            fills += 1
        elif not enter and units:
            traded += units * mid
            costs += commission + units * mid * fraction
            cash = units * mid * (1 - fraction) - commission
            units = 0.0
            fills += 1
        end = cash + units * mid
        if end <= 0:
            raise ValueError("Capital agotado en la simulación")
        peak = max(peak, end)
        drawdown = max(drawdown, 1 - end / peak)
        equity.append(end)
    return {
        "start_chf": capital,
        "end_chf": equity[-1],
        "net_return": equity[-1] / capital - 1,
        "max_drawdown": drawdown,
        "turnover_over_start": traded / capital,
        "cost_chf": costs,
        "fills": fills,
        "daily_returns": [b / a - 1 for a, b in zip(equity, equity[1:])],
    }


def paired_interval(active, benchmark):
    """Exploratory 95% block-bootstrap interval for mean daily excess, paired by date."""
    excess = [a - b for a, b in zip(active, benchmark, strict=True)]
    rng = random.Random(1470)
    block, n = 5, len(excess)
    means = []
    for _ in range(500):
        sample = []
        while len(sample) < n:
            start = rng.randrange(n)
            sample.extend(excess[(start + k) % n] for k in range(block))
        means.append(mean(sample[:n]))
    means.sort()
    return [means[12], means[487]]


def evaluate(rows):
    dates, prices = zip(*rows)
    if len(rows) < 280 or any(a >= b for a, b in zip(dates, dates[1:])):
        raise ValueError(
            "Se requiere una serie cronológica de al menos 280 referencias"
        )
    if not all(math.isfinite(p) and p > 0 for p in prices):
        raise ValueError("Referencia inválida")
    start = 201
    accounts = []
    for euros in (100, 10000):
        capital = euros * prices[start - 1]
        schedule, splits = [], []
        for split in range(start, len(prices), 63):
            train_start = 61
            historical_capital = euros * prices[train_start - 1]
            ratings = {
                k: simulate(
                    prices, train_start, [k] * (split - train_start), historical_capital
                )["net_return"]
                for k in (5, 20, 60)
            }
            best = max(ratings, key=ratings.get)
            count = min(63, len(prices) - split)
            schedule.extend([best] * count)
            splits.append(
                {
                    "train_through": dates[split - 1],
                    "test_from": dates[split],
                    "test_through": dates[split + count - 1],
                    "momentum_days": best,
                }
            )
        active = simulate(prices, start, schedule, capital)
        passive = simulate(prices, start, [0] * len(schedule), capital)
        interval = paired_interval(
            active.pop("daily_returns"), passive.pop("daily_returns")
        )
        accounts.append(
            {
                "starting_eur_equivalent": euros,
                "momentum": active,
                "buy_hold_eur": passive,
                "cash_chf_unremunerated": capital,
                "mean_daily_excess_interval95": interval,
                "walk_forward": splits,
            }
        )
    return {
        "data_kind": "histórico BCE, ejecuciones hipotéticas",
        "accounts": accounts,
        "commission_chf_per_fill": 0.25,
        "half_spread_bps": 3.0,
        "slippage_bps": 1.0,
        "from": dates[start],
        "through": dates[-1],
        "sessions": len(prices) - start,
    }
