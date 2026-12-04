"""Cost-aware measurements and explicit time-aware research validation.

Every reported return is only as credible as the supplied data and timing. These
utilities do not establish live profitability, independence or freedom from
selection bias automatically. No model is fitted by a splitting utility.
"""
from __future__ import annotations

from itertools import combinations
from math import ceil, comb
from typing import Callable

import numpy as np
from scipy.stats import kurtosis, norm, rankdata, skew


def _vector(x, name="returns", minimum=1):
    a = np.asarray(x, dtype=float)
    if a.ndim != 1 or len(a) < minimum or not np.isfinite(a).all():
        raise ValueError(f"{name} must be a finite vector with at least {minimum} values")
    return a


def apply_transaction_costs(gross_returns, turnover, *, fee_bps=0.0,
                            slippage_bps=0.0, borrow_costs=None) -> np.ndarray:
    """Subtract same-period costs as fractions of beginning-of-period equity.

    turnover=sum(abs(traded_notional))/equity, without dividing by two. Basis
    points are per traded notional. borrow_costs is a scalar or vector of already
    converted per-period equity fractions. No implicit annualization is applied.
    """
    r = _vector(gross_returns, "gross_returns")
    t = np.broadcast_to(np.asarray(turnover, dtype=float), r.shape)
    b = np.zeros_like(r) if borrow_costs is None else np.broadcast_to(np.asarray(borrow_costs, dtype=float), r.shape)
    if not np.isfinite(t).all() or not np.isfinite(b).all() or np.any(t < 0) or np.any(b < 0):
        raise ValueError("turnover and borrowing costs must be finite and nonnegative")
    if not np.isfinite([fee_bps, slippage_bps]).all() or min(fee_bps, slippage_bps) < 0:
        raise ValueError("fees and slippage must be finite and nonnegative")
    return r - t * (fee_bps + slippage_bps) / 10000 - b


def performance_metrics(net_returns, *, periods_per_year=252,
                         risk_free_rate=0.0, trade_pnls=None) -> dict:
    """Metrics from equally spaced NET simple portfolio returns.

    risk_free_rate is annual effective, converted to a per-period rate. Sharpe
    uses sample volatility; Sortino uses the RMS shortfall over ALL observations.
    Max drawdown is a positive fraction and includes initial equity=1. Profit
    factor/win rate/expectancy use trade_pnls if supplied; otherwise they describe
    PERIOD returns, explicitly labelled. Trade P&L expectancy retains input units.
    Undefined zero-denominator ratios are NaN (positive profit factor with zero
    losses is +inf). Bankruptcy (-100%) is allowed; below -100% is rejected.
    """
    r = _vector(net_returns, minimum=2)
    if np.any(r < -1):
        raise ValueError("returns below -100% require an explicit insolvency model")
    if not np.isfinite([periods_per_year, risk_free_rate]).all() or periods_per_year <= 0 or risk_free_rate <= -1:
        raise ValueError("positive annualization and annual risk-free rate > -100% required")
    equity = np.r_[1.0, np.cumprod(1 + r)]
    if not np.isfinite(equity).all():
        raise ValueError("compounded equity overflowed")
    total = float(equity[-1] - 1)
    cagr = float(equity[-1] ** (periods_per_year / len(r)) - 1)
    rf_period = np.expm1(np.log1p(risk_free_rate) / periods_per_year)
    excess = r - rf_period
    sigma = float(r.std(ddof=1))
    downside = float(np.sqrt(np.mean(np.minimum(excess, 0) ** 2)))
    mean_excess = float(excess.mean())
    sharpe = mean_excess / sigma * np.sqrt(periods_per_year) if sigma > 1e-15 else float("nan")
    sortino = mean_excess / downside * np.sqrt(periods_per_year) if downside > 1e-15 else float("nan")
    dd = equity / np.maximum.accumulate(equity) - 1
    mdd = float(-dd.min())
    calmar = cagr / mdd if mdd > 0 else float("nan")
    pnls = r if trade_pnls is None else _vector(trade_pnls, "trade_pnls")
    gains = float(pnls[pnls > 0].sum())
    losses = float(-pnls[pnls < 0].sum())
    pf = gains / losses if losses > 0 else (float("inf") if gains > 0 else float("nan"))
    longest, run = 0, 0
    for below_peak in dd[1:] < 0:
        run = run + 1 if below_peak else 0
        longest = max(longest, run)
    return {"total_return": total, "cagr": cagr, "sharpe": float(sharpe),
            "sortino": float(sortino), "calmar": float(calmar), "max_drawdown": mdd,
            "annualized_volatility": sigma * np.sqrt(periods_per_year),
            "profit_factor": float(pf), "win_rate": float(np.mean(pnls > 0)),
            "expectancy": float(pnls.mean()), "observations": len(r),
            "longest_drawdown_periods": longest,
            "pnl_statistics_basis": "trades" if trade_pnls is not None else "period_returns"}


def walk_forward_splits(n_samples, train_size, test_size, *, step=None, gap=0,
                        expanding=False):
    """Chronological train/test index pairs with an explicit excluded gap.

    The gap is measured in observations and can cover a label horizon. A sliding
    training window is default. Incomplete final test blocks are not emitted.
    step<test_size creates overlapping tests: do not concatenate them naively.
    """
    step = test_size if step is None else step
    values = [n_samples, train_size, test_size, step, gap]
    if any(not isinstance(v, (int, np.integer)) for v in values):
        raise ValueError("split sizes must be integers")
    if min(n_samples, train_size, test_size, step) < 1 or gap < 0:
        raise ValueError("positive split sizes and nonnegative gap required")
    if train_size + gap + test_size > n_samples:
        raise ValueError("not enough observations for one complete split")
    pairs = []
    for end in range(train_size, n_samples - gap - test_size + 1, step):
        start = 0 if expanding else end - train_size
        pairs.append((np.arange(start, end), np.arange(end + gap, end + gap + test_size)))
    return pairs


def purged_kfold_splits(n_samples, *, n_splits=5, event_ends=None, purge=0, embargo=0):
    """Contiguous K-fold with label-overlap purging and a post-test embargo.

    Each sample i has label interval [i,event_ends[i]], INCLUSIVE; absent ends=i.
    Remove training intervals overlapping any test-label interval. Also remove
    `purge` observations before the test starts and after its labels end, plus
    `embargo` observations after the test-label end (the larger exclusion wins).
    Counts are observations, not percentages. Training may contain future data:
    this is diagnostic purged CV, NOT a chronological deployment simulation.
    """
    vals = [n_samples, n_splits, purge, embargo]
    if any(not isinstance(v, (int, np.integer)) for v in vals):
        raise ValueError("sample/fold/purge/embargo counts must be integers")
    if not 2 <= n_splits <= n_samples or min(purge, embargo) < 0:
        raise ValueError("invalid fold count or negative exclusion")
    indices = np.arange(n_samples)
    if event_ends is None:
        ends = indices.copy()
    else:
        raw = np.asarray(event_ends)
        if raw.shape != (n_samples,) or not np.issubdtype(raw.dtype, np.integer):
            raise ValueError("event_ends must be an integer vector of sample indices")
        ends = raw.astype(int)
        if np.any(ends < indices) or np.any(ends >= n_samples):
            raise ValueError("event end must lie between sample start and last observation")
    pairs = []
    for test in np.array_split(indices, n_splits):
        start, label_end = int(test[0]), int(ends[test].max())
        overlapping = (indices <= label_end) & (ends >= start)
        near = (indices >= start - purge) & (indices <= label_end + max(purge, embargo))
        train = indices[~(overlapping | near)]
        if len(train) == 0:
            raise ValueError("purge/embargo removed all training observations in a fold")
        pairs.append((train, test.copy()))
    return pairs


def block_bootstrap(returns, *, block_size=5, n_bootstrap=1000,
                    statistic: Callable = np.mean, confidence=0.95, seed=0) -> dict:
    """Circular moving-block bootstrap percentile interval for a scalar statistic.

    Fixed-length contiguous blocks are drawn with replacement and concatenated,
    truncating to original length. Circular wrap-around is intentional. This
    preserves local dependence only; it does not correct a selected strategy or
    guarantee robustness across market regimes.
    """
    r = _vector(returns, minimum=2)
    if not isinstance(block_size, (int, np.integer)) or not 1 <= block_size <= len(r):
        raise ValueError("block_size must be an integer between 1 and sample length")
    if not isinstance(n_bootstrap, (int, np.integer)) or n_bootstrap < 2 or not 0 < confidence < 1:
        raise ValueError("at least two bootstraps and confidence in (0,1) required")
    rng = np.random.default_rng(seed)
    values = np.empty(n_bootstrap)
    n_blocks = ceil(len(r) / block_size)
    offsets = np.arange(block_size)
    for i in range(n_bootstrap):
        starts = rng.integers(0, len(r), size=n_blocks)
        sample = ((starts[:, None] + offsets) % len(r)).ravel()[:len(r)]
        values[i] = statistic(r[sample])
    observed = float(statistic(r))
    if not np.isfinite(values).all() or not np.isfinite(observed):
        raise ValueError("statistic must be finite for the observed and all bootstrap samples")
    lower, upper = np.quantile(values, [(1 - confidence) / 2, (1 + confidence) / 2])
    return {"observed": observed, "estimates": values,
            "confidence_interval": (float(lower), float(upper)),
            "confidence": confidence, "block_size": int(block_size), "seed": seed}


def probabilistic_sharpe(returns, *, benchmark_sharpe=0.0) -> dict:
    """Bailey-Lopez de Prado PSR using NONANNUALIZED excess-return Sharpe ratios.

    Input should already be net of costs and the per-period risk-free return.
    PSR=Phi((SR-SR0)*sqrt(n-1)/sqrt(1-skew*SR+(kurtosis-1)*SR^2/4)).
    Kurtosis is Pearson (normal=3), with bias-corrected sample moments. This
    asymptotic approximation does not adjust for serial dependence automatically.
    Reference: https://davidhbailey.com/dhbpapers/deflated-sharpe.pdf
    """
    r = _vector(returns, minimum=4)
    if not np.isfinite(benchmark_sharpe):
        raise ValueError("benchmark_sharpe must be finite and per period")
    sd = r.std(ddof=1)
    if sd <= 1e-15:
        raise ValueError("Sharpe inference requires nonzero return variability")
    sr = float(r.mean() / sd)
    s = float(skew(r, bias=False))
    k = float(kurtosis(r, fisher=False, bias=False))
    variance = 1 - s * sr + (k - 1) * sr**2 / 4
    if not np.isfinite(variance) or variance <= 0:
        raise ValueError("estimated Sharpe variance is nonpositive; asymptotic approximation invalid")
    z = (sr - benchmark_sharpe) * np.sqrt(len(r) - 1) / np.sqrt(variance)
    return {"probability": float(norm.cdf(z)), "sharpe_per_period": sr,
            "benchmark_sharpe": float(benchmark_sharpe), "skewness": s,
            "pearson_kurtosis": k, "observations": len(r)}


def deflated_sharpe(returns, *, n_trials, trial_sharpes=None,
                    trials_sharpe_std=None) -> dict:
    """DSR: PSR against the expected maximum Sharpe under multiple testing.

    Provide the standard deviation of PER-PERIOD Sharpe ratios over ALL trials,
    or their actual vector. n_trials is the declared number of independent trials;
    do not pass only the winners. Dependence/effective trial counts are not inferred.
    SR0 = sigma_trials * [(1-gamma)*Phi^-1(1-1/N)
                         + gamma*Phi^-1(1-1/(N*e))], gamma=Euler constant.
    The null mean is zero. N=1 reduces to PSR at zero. This is a statistical
    diagnostic, not a probability that future live trading will be profitable.
    Reference: Bailey & Lopez de Prado (2014), deflated-sharpe.pdf, equations 1,3.
    """
    if not isinstance(n_trials, (int, np.integer)) or n_trials < 1:
        raise ValueError("n_trials must be a positive integer")
    if trial_sharpes is not None and trials_sharpe_std is not None:
        raise ValueError("provide trial_sharpes OR trials_sharpe_std, not both")
    if n_trials == 1:
        threshold = 0.0
        sigma = 0.0
    else:
        if trial_sharpes is not None:
            scores = _vector(trial_sharpes, "trial_sharpes", minimum=2)
            sigma = float(scores.std(ddof=1))
        elif trials_sharpe_std is not None:
            sigma = float(trials_sharpe_std)
        else:
            raise ValueError("multiple testing requires Sharpe dispersion across trials")
        if not np.isfinite(sigma) or sigma < 0:
            raise ValueError("trials_sharpe_std must be finite and nonnegative")
        gamma = 0.5772156649015329
        threshold = sigma * ((1 - gamma) * norm.isf(1 / n_trials)
                             + gamma * norm.isf(1 / (n_trials * np.e)))
    result = probabilistic_sharpe(returns, benchmark_sharpe=threshold)
    return {**result, "deflated_sharpe_probability": result["probability"],
            "n_trials": int(n_trials), "trials_sharpe_std": sigma}


def probability_backtest_overfitting(strategy_returns, *, partitions=8,
                                     metric="sharpe", max_splits=20000) -> dict:
    """Combinatorially symmetric cross-validation (CSCV) PBO diagnostic.

    Matrix columns are ALL tried strategies, rows equally spaced net returns.
    Divide rows into an even number of equal contiguous blocks. For every choice
    of half the blocks, choose the best in-sample strategy, rank it out-of-sample,
    and compute logit(rank/(N+1)), with rank 1 worst. PBO is fraction logits <=0.
    OOS ties use average ranks; IS ties select the first column deterministically.
    This is not a walk-forward simulation or a substitute for untouched future
    data. Strategy fitting/leakage before this matrix cannot be repaired here.
    Reference: https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf
    """
    r = np.asarray(strategy_returns, dtype=float)
    if r.ndim != 2 or r.shape[1] < 2 or not np.isfinite(r).all():
        raise ValueError("finite observations-by-strategies matrix with >=2 strategies required")
    if not isinstance(partitions, (int, np.integer)) or partitions < 2 or partitions % 2:
        raise ValueError("partitions must be an even positive integer >=2")
    if r.shape[0] % partitions or r.shape[0] < 2 * partitions:
        raise ValueError("observations must divide equally into blocks of at least two rows")
    count = comb(partitions, partitions // 2)
    if count > max_splits:
        raise ValueError(f"CSCV requires {count} splits, above max_splits")
    if metric not in {"sharpe", "mean"}:
        raise ValueError("metric must be sharpe or mean")
    blocks = np.split(np.arange(len(r)), partitions)
    logits, selected = [], []

    def scores(indices):
        sample = r[indices]
        if metric == "mean":
            return sample.mean(axis=0)
        std = sample.std(axis=0, ddof=1)
        if np.any(std <= 1e-15):
            raise ValueError("zero-variance strategy in a CSCV fold; Sharpe is undefined")
        return sample.mean(axis=0) / std

    for subset in combinations(range(partitions), partitions // 2):
        ins = np.concatenate([blocks[i] for i in subset])
        outs = np.concatenate([blocks[i] for i in range(partitions) if i not in subset])
        winner = int(np.argmax(scores(ins)))
        rank = rankdata(scores(outs), method="average")[winner]
        relative = rank / (r.shape[1] + 1)
        logits.append(np.log(relative / (1 - relative)))
        selected.append(winner)
    values = np.asarray(logits)
    return {"pbo": float(np.mean(values <= 0)), "logits": values,
            "selected_strategies": np.asarray(selected), "splits": count,
            "partitions": int(partitions), "metric": metric}
