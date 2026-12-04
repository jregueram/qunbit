"""Deterministic risk measurements and decision gates for offline research.

No live execution is implemented. Fractions use decimal units; drawdown and risk
limits are positive magnitudes. Risk models describe assumptions, not guarantees.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import floor
from typing import Mapping, Sequence

import numpy as np


def _finite_vector(x, name="values"):
    a = np.asarray(x, dtype=float)
    if a.ndim != 1 or a.size == 0 or not np.isfinite(a).all():
        raise ValueError(f"{name} must be a nonempty finite vector")
    return a


def historical_var_cvar(returns, confidence=0.95) -> dict:
    """Empirical one-period loss VaR and expected shortfall (CVaR).

    Returns are portfolio simple returns. Loss=-return, so an all-profitable
    sample may have NEGATIVE VaR/CVaR; values are not artificially floored at 0.
    VaR uses the inverse empirical CDF. CVaR averages the worst (1-confidence)
    probability mass, including a fractional boundary observation when needed.
    This avoids averaging every tied loss at the quantile threshold.
    """
    r = _finite_vector(returns, "returns")
    if not np.isfinite(confidence) or not 0 < confidence < 1:
        raise ValueError("confidence must be in (0,1)")
    losses = -r
    var = float(np.quantile(losses, confidence, method="inverted_cdf"))
    ordered = np.sort(losses)[::-1]
    mass = len(r) * (1 - confidence)
    whole = int(np.floor(mass))
    remainder = mass - whole
    total = float(ordered[:whole].sum())
    if remainder > 0 and whole < len(r):
        total += remainder * ordered[whole]
    return {"var": var, "cvar": float(total / mass), "confidence": float(confidence),
            "observations": len(r)}


def drawdown(equity) -> dict:
    """Drawdown series <=0 and maximum drawdown as a positive fraction.

    equity must include the initial account value, be strictly positive initially,
    and nonnegative thereafter. A zero value represents complete loss (-100%).
    """
    e = _finite_vector(equity, "equity")
    if e[0] <= 0 or np.any(e < 0):
        raise ValueError("initial equity must be positive and all equity nonnegative")
    peaks = np.maximum.accumulate(e)
    series = e / peaks - 1
    trough = int(np.argmin(series))
    peak = int(np.argmax(e[:trough + 1]))
    recovered = np.flatnonzero(e[trough + 1:] >= e[peak])
    recovery = int(trough + 1 + recovered[0]) if recovered.size else None
    return {"series": series, "max_drawdown": float(-series[trough]),
            "peak_index": peak, "trough_index": trough, "recovery_index": recovery}


def fractional_kelly(win_probability, payoff_ratio, *, fraction=0.25,
                     max_leverage=1.0, allow_short=False) -> float:
    """Fractional binary-bet Kelly: fraction*(p-(1-p)/b), bounded by leverage.

    payoff_ratio b is net profit per unit LOST on a losing bet. Probabilities and
    payouts must already account for costs. This is not a continuous-return Kelly
    estimator. Negative edge yields zero unless allow_short is explicitly True.
    """
    p, b = float(win_probability), float(payoff_ratio)
    if not np.isfinite([p, b, fraction, max_leverage]).all():
        raise ValueError("Kelly parameters must be finite")
    if not 0 <= p <= 1 or b <= 0 or not 0 <= fraction <= 1 or max_leverage < 0:
        raise ValueError("invalid probability, payoff, fraction or leverage")
    f = fraction * (p - (1 - p) / b)
    return float(np.clip(f, -max_leverage if allow_short else 0, max_leverage))


def position_size(equity, risk_fraction, entry_price, stop_price, *, side="long",
                  max_notional=None, lot_size=1.0) -> float:
    """Unsigned quantity rounded DOWN to lot_size, using a fixed stop distance.

    equity, entry and stop must share a currency; one unit has P&L equal to its
    price change (no futures multiplier). Gaps, fees and slippage may exceed the
    risk budget. max_notional optionally limits gross position value.
    """
    vals = [equity, risk_fraction, entry_price, stop_price, lot_size]
    if not np.isfinite(vals).all() or equity <= 0 or min(entry_price, stop_price, lot_size) <= 0:
        raise ValueError("positive finite equity, prices and lot_size required")
    if not 0 <= risk_fraction <= 1 or side not in {"long", "short"}:
        raise ValueError("risk_fraction must be in [0,1]; side long or short")
    distance = entry_price - stop_price if side == "long" else stop_price - entry_price
    if distance <= 0:
        raise ValueError("stop must be below entry for long and above entry for short")
    quantity = equity * risk_fraction / distance
    if max_notional is not None:
        if not np.isfinite(max_notional) or max_notional < 0:
            raise ValueError("max_notional must be finite and nonnegative")
        quantity = min(quantity, max_notional / entry_price)
    return float(floor(quantity / lot_size + 1e-12) * lot_size)


def exposure_report(weights, *, covariance=None, groups: Sequence[str] | None = None) -> dict:
    """Net/gross exposure, absolute-weight HHI and optional covariance diagnostics.

    Weights may include shorts and leverage. HHI normalizes absolute weights by
    gross exposure; zero gross produces HHI=0. Group exposure is both net and gross.
    Correlation diagnostics ignore zero-variance assets and unheld positions.
    """
    w = _finite_vector(weights, "weights")
    gross = float(np.abs(w).sum())
    hhi = float(np.sum((np.abs(w) / gross) ** 2)) if gross else 0.0
    result = {"net_exposure": float(w.sum()), "gross_exposure": gross,
              "largest_position": float(np.abs(w).max()), "hhi": hhi,
              "effective_positions": 1 / hhi if hhi else 0.0}
    if groups is not None:
        if len(groups) != len(w):
            raise ValueError("one group label per asset required")
        result["groups"] = {
            str(g): {"net": float(w[np.asarray(groups) == g].sum()),
                     "gross": float(np.abs(w[np.asarray(groups) == g]).sum())}
            for g in dict.fromkeys(groups)
        }
    if covariance is not None:
        cov = _covariance(covariance, len(w))
        sigma = np.sqrt(np.maximum(0, np.diag(cov)))
        den = np.outer(sigma, sigma)
        corr = np.divide(cov, den, out=np.zeros_like(cov), where=den > 0)
        corr = np.clip(corr, -1, 1)
        held = (np.abs(w) > 1e-12) & (sigma > 0)
        mask = np.outer(held, held) & ~np.eye(len(w), dtype=bool)
        result.update({"volatility": float(np.sqrt(max(0, w @ cov @ w))),
                       "correlation": corr,
                       "max_abs_correlation": float(np.abs(corr[mask]).max()) if mask.any() else 0.0})
    return result


def _covariance(covariance, n):
    cov = np.asarray(covariance, dtype=float)
    if cov.shape != (n, n) or not np.isfinite(cov).all() or not np.allclose(cov, cov.T, atol=1e-12):
        raise ValueError("finite symmetric covariance matching the asset count required")
    tolerance = 1e-10 * max(float(np.max(np.abs(cov))), 1e-12)
    if np.linalg.eigvalsh(cov).min() < -tolerance:
        raise ValueError("covariance must be positive semidefinite")
    return (cov + cov.T) / 2


def stress_test(weights, scenarios, *, equity=1.0) -> dict:
    """Apply explicit asset simple-return shocks to static signed positions.

    scenarios shape (scenarios, assets); scenarios are NOT probabilities. Does not
    model option convexity, margin calls, changing correlations or forced sales.
    """
    w = _finite_vector(weights, "weights")
    s = np.asarray(scenarios, dtype=float)
    if s.ndim != 2 or s.shape[1] != len(w) or s.shape[0] == 0 or not np.isfinite(s).all():
        raise ValueError("finite (scenarios, assets) shock matrix required")
    if np.any(s < -1) or not np.isfinite(equity) or equity <= 0:
        raise ValueError("asset shocks cannot be below -100%; equity must be positive")
    returns = s @ w
    return {"returns": returns, "pnl": equity * returns,
            "worst_return": float(returns.min()), "worst_pnl": float(equity * returns.min())}


def monte_carlo_risk(expected_log_returns, log_covariance, weights, *, horizon=20,
                     simulations=10000, confidence=0.95, seed=0) -> dict:
    """Seeded buy-and-hold multivariate lognormal horizon model.

    Inputs are mean and covariance of ONE-PERIOD LOG returns, not simple returns.
    IID Gaussian log increments imply a horizon draw with mean h*mu and h*cov.
    Cash return is zero; initial signed weights stay fixed in units, no rebalancing.
    Leverage can produce losses below -100%; no margin enforcement is simulated.
    """
    mu, w = _finite_vector(expected_log_returns), _finite_vector(weights)
    if mu.shape != w.shape:
        raise ValueError("weights and expected log returns must match")
    cov = _covariance(log_covariance, len(mu))
    if not isinstance(horizon, (int, np.integer)) or horizon < 1:
        raise ValueError("horizon must be a positive integer")
    if not isinstance(simulations, (int, np.integer)) or simulations < 2:
        raise ValueError("simulations must be an integer >=2")
    rng = np.random.default_rng(seed)
    samples = rng.multivariate_normal(mu * horizon, cov * horizon, size=simulations,
                                      check_valid="raise")
    with np.errstate(over="raise", invalid="raise"):
        try:
            terminal_returns = np.expm1(samples) @ w
        except FloatingPointError as exc:
            raise ValueError("Monte Carlo assumptions produced numerical overflow") from exc
    measures = historical_var_cvar(terminal_returns, confidence)
    return {**measures, "returns": terminal_returns, "mean_return": float(terminal_returns.mean()),
            "horizon": int(horizon), "seed": seed,
            "probability_loss": float(np.mean(terminal_returns < 0))}


@dataclass(frozen=True)
class RiskLimits:
    """Research defaults, not suitability advice; inclusive hard-stop thresholds."""
    max_drawdown: float = 0.20
    max_daily_loss: float = 0.03
    max_gross_exposure: float = 1.0
    max_position_weight: float = 0.25
    max_data_age_seconds: float = 3600.0
    max_order_notional: float = 100.0

    def __post_init__(self):
        values = list(vars(self).values())
        if not np.isfinite(values).all() or any(v < 0 for v in values):
            raise ValueError("risk limits must be finite and nonnegative")
        if self.max_drawdown > 1 or self.max_daily_loss > 1:
            raise ValueError("drawdown and daily loss limits must be <=1")


def check_risk(weights, *, equity, peak_equity, day_start_equity, data_age_seconds,
               order_notional=0.0, limits: RiskLimits | None = None,
               manual_kill=False, venue_healthy=True) -> dict:
    """Fail-closed, deterministic permission check; never executes trades.

    Reasons are stable strings. A kill condition denies ALL new risk; a broker
    adapter must separately define risk-reducing liquidation. Cash and margin
    permissions cannot be inferred here. Loss thresholds trigger at equality;
    exposure/order caps trigger only when exceeded.
    """
    limits = limits or RiskLimits()
    reasons = []
    if manual_kill:
        reasons.append("manual_kill")
    if not venue_healthy:
        reasons.append("venue_unhealthy")
    try:
        w = _finite_vector(weights, "weights")
        numeric = [equity, peak_equity, day_start_equity, data_age_seconds, order_notional]
        if not np.isfinite(numeric).all() or min(equity, peak_equity, day_start_equity) <= 0:
            raise ValueError("invalid equity")
        if peak_equity < equity or data_age_seconds < 0:
            raise ValueError("invalid peak or data age")
    except (ValueError, TypeError):
        reasons.append("invalid_input")
        return {"allowed": False, "kill_switch": True, "reasons": reasons}
    dd = max(0.0, 1 - equity / peak_equity)
    day_loss = max(0.0, 1 - equity / day_start_equity)
    if dd + 1e-12 >= limits.max_drawdown:
        reasons.append("drawdown_limit")
    if day_loss + 1e-12 >= limits.max_daily_loss:
        reasons.append("daily_loss_limit")
    if np.abs(w).sum() > limits.max_gross_exposure + 1e-12:
        reasons.append("gross_exposure_limit")
    if np.abs(w).max() > limits.max_position_weight + 1e-12:
        reasons.append("concentration_limit")
    if data_age_seconds > limits.max_data_age_seconds:
        reasons.append("stale_data")
    if abs(order_notional) > limits.max_order_notional:
        reasons.append("order_notional_limit")
    return {"allowed": not reasons, "kill_switch": bool(reasons), "reasons": reasons,
            "drawdown": dd, "daily_loss": day_loss}
