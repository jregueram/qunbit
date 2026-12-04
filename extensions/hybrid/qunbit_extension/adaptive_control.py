"""Algorithm-controlled long/cash allocation, without fixed strategic caps.

This module estimates decisions; it does not promise returns. Means, covariance
and the cash rate must describe the SAME holding period in decimal-return units.
Cash is a genuine optimization choice with zero modeled variance. Each asset
and cash have bounds [0, 1]; there is no fixed cash floor or concentration cap.
PAPER execution rechecks cash including fees, current quotes and actual depth.
"""
from __future__ import annotations

import math
import numpy as np
from scipy.optimize import minimize

from .execution import make_algorithm_broker
from .portfolio import rebalance_plan


def _scalar(value, name: str, *, nonnegative: bool = False) -> float:
    if isinstance(value, (bool, np.bool_)):
        raise ValueError(f"{name} must be a finite number")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(result) or (nonnegative and result < 0):
        raise ValueError(f"{name} must be finite" + (" and nonnegative" if nonnegative else ""))
    return result


def optimize_dynamic_allocation(expected_returns, covariance, previous_weights=None,
                                cash_rate=0.0, fee_bps=0.0, risk_aversion=5.0) -> dict:
    """Optimize risky assets plus cash, with no percentage policy ceilings.

    ``expected_returns`` is a finite length-N vector of simple expected returns;
    ``covariance`` is its N-by-N positive-semidefinite covariance for the same
    period. ``cash_rate`` is the corresponding deterministic cash return, not
    an annual rate unless all other inputs are annual. ``fee_bps`` is a one-way
    cost per traded risky-asset notional (1 bps = 0.0001). It does not charge a
    second fee to the balancing cash movement. ``risk_aversion`` is nonnegative.

    Minimize lambda*w'Cov*w - mu'w - cash_rate*cash + fee*sum(abs(w-previous)).
    The SLSQP program uses linear epigraph constraints for turnover. Previous
    weights may contain N risky weights (cash is the remainder), or N+1 weights
    including cash; omission means initially all cash. Inputs cannot short or
    borrow. Returned weights are fractions of target post-trade equity. The
    cost term is a portfolio-return estimate; use ``plan_dynamic_rebalance``
    for a self-financing monetary plan and the broker for actual fill costs.
    """
    mu = np.asarray(expected_returns, dtype=float)
    cov = np.asarray(covariance, dtype=float)
    if mu.ndim != 1 or len(mu) < 1 or not np.isfinite(mu).all():
        raise ValueError("expected_returns must be a nonempty finite vector")
    n = len(mu)
    if cov.shape != (n, n) or not np.isfinite(cov).all():
        raise ValueError("covariance must be finite and match expected_returns")
    if not np.allclose(cov, cov.T, atol=1e-12, rtol=1e-9):
        raise ValueError("covariance must be symmetric")
    cov = (cov + cov.T) / 2
    eigenvalues, eigenvectors = np.linalg.eigh(cov)
    tolerance = 1e-10 * max(1.0, float(np.max(np.abs(cov))))
    if eigenvalues[0] < -tolerance:
        raise ValueError("covariance must be positive semidefinite")
    if eigenvalues[0] < 0:
        cov = (eigenvectors * np.maximum(eigenvalues, 0)) @ eigenvectors.T
    cash_rate = _scalar(cash_rate, "cash_rate")
    fee_bps = _scalar(fee_bps, "fee_bps", nonnegative=True)
    risk_aversion = _scalar(risk_aversion, "risk_aversion", nonnegative=True)
    if fee_bps >= 10000:
        raise ValueError("fee_bps must be below 10000")
    fee_rate = fee_bps / 10000

    if previous_weights is None:
        previous = np.r_[np.zeros(n), 1.0]
    else:
        previous = np.asarray(previous_weights, dtype=float)
        if previous.shape == (n,):
            previous = np.r_[previous, 1 - previous.sum()]
        if (previous.shape != (n + 1,) or not np.isfinite(previous).all()
                or np.any(previous < -1e-10) or np.any(previous > 1 + 1e-10)
                or abs(previous.sum() - 1) > 1e-8):
            raise ValueError("previous_weights must describe a long/cash portfolio summing to one")
        previous = np.clip(previous, 0, 1)
        previous /= previous.sum()

    # Variables are N risky weights, one cash weight and N absolute turnovers.
    initial = np.r_[previous, np.zeros(n)]
    scale = max(float(np.max(np.abs(mu))), abs(cash_rate), fee_rate,
                risk_aversion * float(np.max(np.abs(cov))), 1e-10)
    dimension = 2 * n + 1
    sum_jac = np.r_[np.ones(n + 1), np.zeros(n)]
    positive = np.zeros((n, dimension))
    negative = np.zeros((n, dimension))
    positive[:, :n], negative[:, :n] = -np.eye(n), np.eye(n)
    positive[:, n + 1:] = np.eye(n)
    negative[:, n + 1:] = np.eye(n)

    def objective(x):
        w = x[:n]
        return (risk_aversion * (w @ cov @ w) - mu @ w
                - cash_rate * x[n] + fee_rate * x[n + 1:].sum()) / scale

    def gradient(x):
        return np.r_[2 * risk_aversion * cov @ x[:n] - mu,
                     -cash_rate, np.full(n, fee_rate)] / scale

    constraints = [
        {"type": "eq", "fun": lambda x: float(x[:n + 1].sum() - 1),
         "jac": lambda x: sum_jac},
        {"type": "ineq", "fun": lambda x: positive @ x + previous[:n],
         "jac": lambda x: positive},
        {"type": "ineq", "fun": lambda x: negative @ x - previous[:n],
         "jac": lambda x: negative},
    ]
    fit = minimize(objective, initial, jac=gradient, method="SLSQP",
                   bounds=[(0.0, 1.0)] * dimension, constraints=constraints,
                   options={"ftol": 1e-12, "maxiter": 2000})
    if not fit.success or not np.isfinite(fit.x).all():
        raise RuntimeError(f"Dynamic allocation optimization failed: {fit.message}")
    allocation = fit.x[:n + 1]
    if (abs(allocation.sum() - 1) > 1e-7 or np.min(allocation) < -1e-8
            or np.min(positive @ fit.x + previous[:n]) < -1e-7
            or np.min(negative @ fit.x - previous[:n]) < -1e-7):
        raise RuntimeError("Dynamic allocation solver returned an infeasible portfolio")
    allocation = np.clip(allocation, 0, 1)
    allocation /= allocation.sum()
    weights, cash_weight = allocation[:n], float(allocation[n])
    variance = max(0.0, float(weights @ cov @ weights))
    turnover = float(np.abs(weights - previous[:n]).sum())
    gross_return = float(mu @ weights + cash_rate * cash_weight)
    estimated_cost = fee_rate * turnover
    value = risk_aversion * variance - gross_return + estimated_cost
    return {
        "weights": weights, "cash_weight": cash_weight,
        "expected_return": gross_return, "expected_return_net": gross_return - estimated_cost,
        "estimated_cost_fraction": estimated_cost, "turnover": turnover,
        "variance": variance, "volatility": math.sqrt(variance), "objective": value,
        "risk_aversion": risk_aversion, "strategic_caps": None,
        "policy": "algorithm_controlled", "feasible": True, "solver": "scipy_slsqp",
    }


def check_dynamic_feasibility(weights, cash_weight, *, equity, data_age_seconds,
                               max_data_age_seconds=60.0, owner_stop=False) -> dict:
    """Check only long/cash solvency, data validity and an explicit owner stop.

    Weights and cash are nonnegative fractions summing to one, equity is positive
    account-currency money, and ages are elapsed seconds. An unknown age (None,
    NaN), future observation (negative age) or stale quote is rejected. Missing
    prices must never be disguised as an age of zero. No previous peak, daily or
    session-loss percentage participates in this decision. Quotes themselves are
    validated again by ``Quote``/``PaperBroker`` before any PAPER execution.
    """
    reasons = []
    if not isinstance(owner_stop, (bool, np.bool_)):
        reasons.append("invalid_owner_stop")
    elif owner_stop:
        reasons.append("owner_stop")
    try:
        w = np.asarray(weights, dtype=float)
        c = _scalar(cash_weight, "cash_weight")
        if w.ndim != 1 or len(w) < 1 or not np.isfinite(w).all():
            reasons.append("invalid_weights")
        elif np.any(w < -1e-10) or np.any(w > 1 + 1e-10) or c < -1e-10 or c > 1 + 1e-10:
            reasons.append("short_or_borrowing_not_allowed")
        elif abs(float(w.sum()) + c - 1) > 1e-8:
            reasons.append("weights_and_cash_must_sum_to_one")
    except (TypeError, ValueError, OverflowError):
        reasons.append("invalid_weights_or_cash")
    try:
        if _scalar(equity, "equity") <= 0:
            reasons.append("nonpositive_equity")
    except ValueError:
        reasons.append("invalid_equity")
    try:
        age = _scalar(data_age_seconds, "data_age_seconds", nonnegative=True)
        max_age = _scalar(max_data_age_seconds, "max_data_age_seconds", nonnegative=True)
        if age > max_age:
            reasons.append("stale_data")
    except ValueError:
        reasons.append("invalid_or_unknown_data_age")
    return {"allowed": not reasons, "reasons": reasons,
            "policy": "algorithm_controlled", "strategic_caps": None}


def plan_dynamic_rebalance(current_weights, target_weights, equity, *,
                           fee_bps=0.0, slippage_bps=0.0) -> dict:
    """Compute self-financing risky-asset trades with no fixed notional cap.

    Inputs are risky-asset fractions of current/target equity; unassigned equity
    is cash. Output monetary amounts share ``equity`` currency. Solve target
    post-trade equity accounting for proportional one-way fees and slippage.
    Sales precede buys in the returned index sequence. This is a monetary plan,
    not a fill: the PAPER broker revalidates dated bid/ask quotes, quantity steps,
    depth, minimum commissions and affordability at every actual execution.
    """
    result = rebalance_plan(current_weights, target_weights, equity,
                            fee_bps=fee_bps, slippage_bps=slippage_bps)
    trades = result["trade_notionals"]
    result["sell_indices"] = np.flatnonzero(trades < -1e-10).tolist()
    result["buy_indices"] = np.flatnonzero(trades > 1e-10).tolist()
    result["strategic_caps"] = None
    result["policy"] = "algorithm_controlled"
    return result


__all__ = ["optimize_dynamic_allocation", "check_dynamic_feasibility",
           "plan_dynamic_rebalance", "make_algorithm_broker"]
