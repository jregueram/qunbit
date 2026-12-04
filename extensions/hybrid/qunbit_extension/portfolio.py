"""Classical portfolio baselines and binary formulations.

Returns, expected returns and covariances must use the SAME observation period.
All rates are fractions (0.01 means 1%). Optimizers estimate allocations, not
future profitability. No function places an order or accesses a broker.
"""
from __future__ import annotations

from itertools import combinations
from math import comb
from typing import Sequence

import numpy as np
import pandas as pd
from scipy.optimize import brentq, linprog, minimize
from scipy.sparse import csr_matrix, eye, hstack, vstack


def _vector(x, name="vector") -> np.ndarray:
    a = np.asarray(x, dtype=float)
    if a.ndim != 1 or a.size == 0 or not np.isfinite(a).all():
        raise ValueError(f"{name} must be a nonempty finite vector")
    return a


def _returns(x) -> np.ndarray:
    a = np.asarray(x, dtype=float)
    if a.ndim != 2 or a.shape[0] < 2 or a.shape[1] < 1 or not np.isfinite(a).all():
        raise ValueError("returns must be a finite (observations >= 2, assets >= 1) matrix")
    if np.any(a < -1):
        raise ValueError("simple asset returns cannot be below -100%")
    return a


def _covariance(cov, n=None) -> np.ndarray:
    a = np.asarray(cov, dtype=float)
    if a.ndim != 2 or a.shape[0] != a.shape[1] or a.shape[0] == 0:
        raise ValueError("covariance must be square and nonempty")
    if n is not None and a.shape != (n, n):
        raise ValueError("covariance dimension does not match expected returns")
    if not np.isfinite(a).all() or not np.allclose(a, a.T, rtol=1e-8, atol=1e-12):
        raise ValueError("covariance must be finite and symmetric")
    a = (a + a.T) / 2
    tolerance = 1e-10 * max(float(np.max(np.abs(a))), 1e-12)
    if np.linalg.eigvalsh(a).min() < -tolerance:
        raise ValueError("covariance must be positive semidefinite")
    return a


def _bounds(bounds, n) -> tuple[np.ndarray, np.ndarray]:
    a = np.asarray(bounds, dtype=float)
    if a.shape == (2,):
        a = np.tile(a, (n, 1))
    if a.shape != (n, 2) or not np.isfinite(a).all() or np.any(a[:, 0] > a[:, 1]):
        raise ValueError("bounds must be a finite (lower, upper) pair or one pair per asset")
    lo, hi = a[:, 0], a[:, 1]
    if lo.sum() > 1 + 1e-12 or hi.sum() < 1 - 1e-12:
        raise ValueError("bounds do not allow weights summing to one")
    return lo, hi


def _initial(lo, hi):
    room = hi - lo
    if np.sum(room) == 0:
        return lo.copy()
    return lo + (1 - lo.sum()) * room / room.sum()


def mean_variance_weights(expected_returns, covariance, *, risk_aversion=1.0,
                          bounds=(0.0, 1.0), target_return=None,
                          current_weights=None, turnover_penalty=0.0) -> np.ndarray:
    """Minimize risk_aversion*w'Cov*w - mu'w + penalty*sum(abs(w-current)).

    Fully invested, with explicit finite bounds; shorting is possible only with
    negative lower bounds. target_return is a minimum expected return PER PERIOD.
    The turnover penalty is a proportional one-way notional cost in return units.
    Infeasibility or solver failure raises; estimates are never silently replaced.
    """
    mu = _vector(expected_returns, "expected_returns")
    cov = _covariance(covariance, len(mu))
    if not np.isfinite([risk_aversion, turnover_penalty]).all() or min(risk_aversion, turnover_penalty) < 0:
        raise ValueError("risk_aversion and turnover_penalty must be nonnegative")
    lo, hi = _bounds(bounds, len(mu))
    old = None if current_weights is None else _vector(current_weights, "current_weights")
    if old is not None and old.shape != mu.shape:
        raise ValueError("current_weights dimension mismatch")
    if turnover_penalty and old is None:
        raise ValueError("turnover_penalty requires current_weights")
    n = len(mu)
    use_turnover = old is not None and turnover_penalty > 0
    constraints = [{"type": "eq", "fun": lambda z: z[:n].sum() - 1.0,
                    "jac": lambda z: np.r_[np.ones(n), np.zeros(len(z) - n)]}]
    if target_return is not None:
        if not np.isfinite(target_return):
            raise ValueError("target_return must be finite")
        constraints.append({"type": "ineq", "fun": lambda z: mu @ z[:n] - target_return,
                            "jac": lambda z: np.r_[mu, np.zeros(len(z) - n)]})
    scale = max(float(np.max(np.abs(mu))), risk_aversion * float(np.max(np.abs(cov))),
                turnover_penalty, 1e-12)

    def objective(z):
        w = z[:n]
        cost = turnover_penalty * z[n:].sum() if use_turnover else 0.0
        return (risk_aversion * (w @ cov @ w) - mu @ w + cost) / scale

    def gradient(z):
        w = z[:n]
        grad = 2 * risk_aversion * cov @ w - mu
        if use_turnover:
            grad = np.r_[grad, np.full(n, turnover_penalty)]
        return grad / scale

    initial = _initial(lo, hi)
    solve_bounds = list(zip(lo, hi))
    if use_turnover:
        initial = np.r_[initial, np.abs(initial - old)]
        solve_bounds += [(0, None)] * n
        constraints.extend([
            {"type": "ineq", "fun": lambda z: z[n:] - z[:n] + old,
             "jac": lambda z: np.hstack([-np.eye(n), np.eye(n)])},
            {"type": "ineq", "fun": lambda z: z[n:] + z[:n] - old,
             "jac": lambda z: np.hstack([np.eye(n), np.eye(n)])},
        ])
    result = minimize(objective, initial, jac=gradient, method="SLSQP",
                      bounds=solve_bounds, constraints=constraints,
                      options={"ftol": 1e-11, "maxiter": 2000})
    w = result.x[:n]
    feasible = (abs(w.sum() - 1) < 1e-7 and np.all(w >= lo - 1e-7)
                and np.all(w <= hi + 1e-7)
                and (target_return is None or mu @ w >= target_return - 1e-8))
    if not result.success or not feasible:
        raise RuntimeError(f"mean-variance optimization failed: {result.message}")
    return w


def cvar_weights(returns, *, confidence=0.95, bounds=(0.0, 1.0),
                 target_return=None, return_reward=0.0) -> np.ndarray:
    """Rockafellar-Uryasev empirical CVaR linear program solved by HiGHS.

    Minimize tail expected loss minus return_reward * sample mean return.
    confidence is in (0,1); losses are negative simple portfolio returns.
    Sparse constraint matrices avoid a dense observations-by-observations array.
    """
    r = _returns(returns)
    t, n = r.shape
    if not 0 < confidence < 1 or not np.isfinite(return_reward) or return_reward < 0:
        raise ValueError("confidence must be in (0,1); return_reward nonnegative")
    lo, hi = _bounds(bounds, n)
    mean = r.mean(axis=0)
    # Variables [w_1..w_n, eta, u_1..u_T]; u_t >= -r_t w - eta.
    c = np.r_[-return_reward * mean, 1.0, np.full(t, 1 / ((1 - confidence) * t))]
    aub = hstack([csr_matrix(-r), csr_matrix(-np.ones((t, 1))), -eye(t)], format="csr")
    bub = np.zeros(t)
    if target_return is not None:
        if not np.isfinite(target_return):
            raise ValueError("target_return must be finite")
        aub = vstack([aub, csr_matrix(np.r_[-mean, np.zeros(1 + t)][None, :])], format="csr")
        bub = np.r_[bub, -target_return]
    aeq = csr_matrix(np.r_[np.ones(n), np.zeros(1 + t)][None, :])
    result = linprog(c, A_ub=aub, b_ub=bub, A_eq=aeq, b_eq=[1.0],
                     bounds=list(zip(lo, hi)) + [(None, None)] + [(0, None)] * t,
                     method="highs")
    if not result.success:
        raise RuntimeError(f"CVaR optimization failed: {result.message}")
    return result.x[:n]


def risk_parity_weights(covariance, budgets=None) -> np.ndarray:
    """Long-only risk-budget portfolio, normalized to sum to one.

    Solve the convex log-barrier risk-budget objective. budgets are strictly
    positive target shares of variance contribution, default equal risk. This
    method has no concentration cap; apply risk checks before accepting weights.
    """
    cov = _covariance(covariance)
    n = len(cov)
    if np.any(np.diag(cov) <= 0):
        raise ValueError("risk parity requires strictly positive asset variances")
    b = np.ones(n) / n if budgets is None else _vector(budgets, "budgets")
    if len(b) != n or np.any(b <= 0):
        raise ValueError("budgets must match covariance and be strictly positive")
    b = b / b.sum()
    c = cov / np.mean(np.diag(cov))
    f = lambda x: 0.5 * (x @ c @ x) - b @ np.log(x)
    jac = lambda x: c @ x - b / x
    initial = np.sqrt(b / np.diag(c))
    result = minimize(f, initial, jac=jac, method="L-BFGS-B", bounds=[(1e-12, None)] * n,
                      options={"ftol": 1e-14, "gtol": 1e-10, "maxiter": 5000})
    w = result.x / result.x.sum()
    variance = float(w @ cov @ w)
    shares = w * (cov @ w) / variance if variance > 0 else np.full(n, np.nan)
    if not result.success or not np.allclose(shares, b, atol=1e-5, rtol=1e-4):
        raise RuntimeError("risk-budget optimization failed or zero-risk degeneracy encountered")
    return w


def select_cardinality(expected_returns, covariance, cardinality, *, risk_aversion=1.0,
                       method="exact", max_combinations=200000, steps=5000,
                       temperature=0.01, seed=0) -> dict:
    """Select EXACTLY k assets, each held at weight 1/k.

    'exact' enumerates all subsets subject to max_combinations. 'local' and
    'annealing' use cardinality-preserving swaps and do not claim optimality.
    temperature is in objective units; seeded heuristics are reproducible.
    """
    mu = _vector(expected_returns, "expected_returns")
    cov = _covariance(covariance, len(mu))
    n = len(mu)
    if not isinstance(cardinality, (int, np.integer)) or not 1 <= cardinality <= n:
        raise ValueError("cardinality must be an integer between 1 and asset count")
    if not np.isfinite(risk_aversion) or risk_aversion < 0:
        raise ValueError("risk_aversion must be nonnegative")
    if method not in {"exact", "local", "annealing"}:
        raise ValueError("unknown selection method")
    k = int(cardinality)

    def objective(indices):
        return float(risk_aversion * cov[np.ix_(indices, indices)].sum() / k**2
                     - mu[indices].sum() / k)

    if method == "exact":
        count = comb(n, k)
        if count > max_combinations:
            raise ValueError(f"exact search needs {count} subsets; choose a heuristic or raise limit")
        best = min((np.array(s, dtype=int) for s in combinations(range(n), k)), key=objective)
        value = objective(best)
    else:
        if not isinstance(steps, (int, np.integer)) or steps < 1:
            raise ValueError("steps must be a positive integer")
        if not np.isfinite(temperature) or temperature <= 0:
            raise ValueError("temperature must be positive")
        rng = np.random.default_rng(seed)
        selected = np.sort(np.argsort(-mu + risk_aversion * np.diag(cov) / k)[:k])
        current = objective(selected)
        best, value = selected.copy(), current
        for i in range(steps if k < n else 0):
            outside = np.setdiff1d(np.arange(n), selected, assume_unique=True)
            candidate = selected.copy()
            candidate[rng.integers(k)] = rng.choice(outside)
            candidate.sort()
            score = objective(candidate)
            cooling = temperature * (0.001 ** (i / max(1, steps - 1)))
            accept = score < current
            if method == "annealing" and not accept:
                accept = rng.random() < np.exp(np.clip((current - score) / cooling, -745, 0))
            if accept:
                selected, current = candidate, score
            if score < value:
                best, value = candidate.copy(), score
    w = np.zeros(n)
    w[best] = 1 / k
    return {"weights": w, "selected": best, "objective": value,
            "method": method, "optimality_proven": method == "exact"}


def add_equality_penalty(qubo, coefficients, target, penalty, *, offset=0.0):
    """Add penalty*(a'x-target)^2 to symmetric x'Qx + offset, x binary.

    The diagonal uses x_i^2=x_i. This supports budget, cardinality, and group
    equality constraints. Inequalities require explicit slack-variable encoding.
    """
    q = np.asarray(qubo, dtype=float)
    a = _vector(coefficients, "coefficients")
    if q.shape != (len(a), len(a)) or not np.isfinite(q).all():
        raise ValueError("QUBO and coefficient dimensions must agree and be finite")
    if not np.isfinite([target, penalty, offset]).all() or penalty <= 0:
        raise ValueError("penalty must be positive; target and offset finite")
    result = (q + q.T) / 2 + penalty * np.outer(a, a)
    result[np.diag_indices_from(result)] -= 2 * penalty * target * a
    return result, float(offset + penalty * target**2)


def portfolio_qubo(expected_returns, covariance, cardinality, *, risk_aversion=1.0,
                   penalty=1.0, linear_constraints: Sequence | None = None):
    """Binary equal-weight portfolio QUBO with a soft cardinality constraint.

    For feasible x, w=x/k and energy=risk_aversion*w'Cov*w-mu'w. Returns (Q, offset)
    for the FULL SYMMETRIC convention x'Qx+offset, not upper-triangular coefficients.
    Extra constraints are (coefficients, target, penalty) triples. A finite penalty
    never by itself certifies feasibility: verify the returned bits separately.
    """
    mu = _vector(expected_returns, "expected_returns")
    cov = _covariance(covariance, len(mu))
    if not isinstance(cardinality, (int, np.integer)) or not 1 <= cardinality <= len(mu):
        raise ValueError("invalid cardinality")
    if not np.isfinite(risk_aversion) or risk_aversion < 0:
        raise ValueError("risk_aversion must be nonnegative")
    k = int(cardinality)
    q = risk_aversion * cov / k**2 - np.diag(mu / k)
    q, constant = add_equality_penalty(q, np.ones(len(mu)), k, penalty)
    for a, b, p in linear_constraints or []:
        q, constant = add_equality_penalty(q, a, b, p, offset=constant)
    return q, constant


def qubo_energy(bits, qubo, offset=0.0) -> float:
    """Evaluate full symmetric QUBO; reject nonbinary inputs."""
    x = _vector(bits, "bits")
    q = np.asarray(qubo, dtype=float)
    if np.any((x != 0) & (x != 1)) or q.shape != (len(x), len(x)) or not np.isfinite(q).all():
        raise ValueError("binary bits and a finite conformable QUBO required")
    if not np.isfinite(offset):
        raise ValueError("offset must be finite")
    return float(x @ q @ x + offset)


def optimize_weights(returns, method="mean_variance", **kwargs) -> np.ndarray:
    """Convenient baseline API: (time, assets) SIMPLE returns -> allocation vector.

    Methods: mean_variance, min_variance, cvar, risk_parity, equal_weight,
    cardinality. Sample moments are computed from the supplied training data only;
    callers must enforce a time split. No annualization is performed.
    """
    r = _returns(returns)
    mu = r.mean(axis=0)
    cov = np.atleast_2d(np.cov(r, rowvar=False, ddof=1))
    if method == "mean_variance":
        return mean_variance_weights(mu, cov, **kwargs)
    if method == "min_variance":
        if "target_return" in kwargs:
            raise ValueError("use mean_variance for a target return constraint")
        return mean_variance_weights(np.zeros_like(mu), cov, **kwargs)
    if method == "cvar":
        return cvar_weights(r, **kwargs)
    if method == "risk_parity":
        return risk_parity_weights(cov, **kwargs)
    if method == "equal_weight":
        if kwargs:
            raise TypeError("equal_weight takes no optimizer options")
        return np.ones(r.shape[1]) / r.shape[1]
    if method == "cardinality":
        return select_cardinality(mu, cov, **kwargs)["weights"]
    raise ValueError(f"unsupported portfolio method: {method}")


def should_rebalance(as_of, last_rebalance=None, *, frequency="monthly",
                     current_weights=None, target_weights=None, drift_threshold=None) -> bool:
    """Calendar boundary OR maximum absolute weight drift trigger.

    Uses calendar periods, not exchange holidays; execute only on an available
    trading observation. Weekly periods start Monday. Dates must be chronological.
    """
    periods = {"daily": "D", "weekly": "W-SUN", "monthly": "M", "quarterly": "Q"}
    if frequency not in periods:
        raise ValueError("frequency must be daily, weekly, monthly or quarterly")
    now = pd.Timestamp(as_of)
    if pd.isna(now):
        raise ValueError("as_of must be a valid timestamp")
    if last_rebalance is None:
        return True
    previous = pd.Timestamp(last_rebalance)
    if pd.isna(previous) or now < previous:
        raise ValueError("last_rebalance must not be after as_of")
    if now.tz is not None:
        now = now.tz_localize(None)
    if previous.tz is not None:
        previous = previous.tz_localize(None)
    calendar = now.to_period(periods[frequency]) != previous.to_period(periods[frequency])
    if drift_threshold is None:
        return bool(calendar)
    if not np.isfinite(drift_threshold) or drift_threshold < 0:
        raise ValueError("drift_threshold must be nonnegative")
    a, b = _vector(current_weights), _vector(target_weights)
    if a.shape != b.shape:
        raise ValueError("weight dimensions must agree")
    return bool(calendar or np.max(np.abs(a - b)) > drift_threshold)


def rebalance_plan(current_weights, target_weights, equity, *, fee_bps=0.0,
                   slippage_bps=0.0) -> dict:
    """Self-financing long-only rebalance including proportional costs.

    Weights may sum to <=1; the remainder is cash. A basis point is 0.0001.
    Solve post_equity + rate*sum(abs(target*post_equity-current*equity)) = equity.
    Signed trade_notionals are in the same currency as equity. Fractional holdings,
    instantaneous execution and linear costs are assumed. No order is submitted.
    """
    old, target = _vector(current_weights), _vector(target_weights)
    if old.shape != target.shape or np.any(old < 0) or np.any(target < 0):
        raise ValueError("matching nonnegative long-only weights required")
    if old.sum() > 1 + 1e-10 or target.sum() > 1 + 1e-10:
        raise ValueError("asset weights cannot exceed one; remainder is cash")
    if not np.isfinite([equity, fee_bps, slippage_bps]).all() or equity <= 0 or min(fee_bps, slippage_bps) < 0:
        raise ValueError("positive equity and nonnegative costs required")
    rate = (fee_bps + slippage_bps) / 10000
    if rate >= 1:
        raise ValueError("combined proportional cost must be below 100%")
    notionals = old * equity
    solve = lambda post: post + rate * np.abs(target * post - notionals).sum() - equity
    post = float(brentq(solve, 0, equity, xtol=max(1e-12, equity * 1e-14)))
    trades = target * post - notionals
    cost = float(rate * np.abs(trades).sum())
    return {"trade_notionals": trades, "cost": cost, "post_equity": post,
            "post_cash": float(post * max(0.0, 1 - target.sum())),
            "gross_turnover": float(np.abs(trades).sum() / equity),
            "target_weights": target.copy()}
