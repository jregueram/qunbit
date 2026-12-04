"""Transparent classical pricing baselines, with explicit model assumptions.

Time is in years; rates, volatility and coupon rates are decimals. Option rates
are continuously compounded. Prices are per unit, without fees, credit risk,
funding spreads, transaction costs or taxes. These are models, not market quotes.
"""
from __future__ import annotations

from math import erfc, sqrt
from statistics import NormalDist

import numpy as np


_STANDARD_NORMAL = NormalDist()


def _normal_cdf(value):
    return 0.5 * erfc(-value / sqrt(2))


def _option_inputs(spot, strike, maturity, rate, volatility, dividend, option):
    if not np.isfinite([spot, strike, maturity, rate, volatility, dividend]).all():
        raise ValueError("option inputs must be finite")
    if spot <= 0 or strike <= 0 or maturity < 0 or volatility < 0:
        raise ValueError("spot/strike must be positive; maturity/volatility nonnegative")
    if option not in {"call", "put"}:
        raise ValueError("option must be call or put")


def black_scholes(spot, strike, maturity, rate, volatility, *, dividend=0.0, option="call") -> float:
    """European Black-Scholes-Merton value with continuous dividend yield.

    Deterministic zero-volatility and expiry cases are evaluated analytically.
    Stock prices follow geometric Brownian motion under a risk-neutral measure.
    """
    _option_inputs(spot, strike, maturity, rate, volatility, dividend, option)
    sign = 1 if option == "call" else -1
    if maturity == 0:
        return float(max(sign * (spot - strike), 0))
    a, b = spot * np.exp(-dividend * maturity), strike * np.exp(-rate * maturity)
    if volatility == 0:
        return float(max(sign * (a - b), 0))
    vt = volatility * np.sqrt(maturity)
    d1 = (np.log(spot / strike) + (rate - dividend + volatility**2 / 2) * maturity) / vt
    d2 = d1 - vt
    return float(sign * (a * _normal_cdf(sign * d1) - b * _normal_cdf(sign * d2)))


def black_scholes_greeks(spot, strike, maturity, rate, volatility, *, dividend=0.0,
                         option="call") -> dict:
    """Analytic Greeks for strictly positive maturity and volatility.

    Delta: per currency unit of spot; gamma: delta per spot unit; vega: per 1.0
    volatility change (divide by 100 for one vol point); rho: per 1.0 rate change;
    theta: calendar-time decay per year (divide by 365 for a calendar day).
    Degenerate expiry/zero-volatility Greeks raise instead of inventing a value.
    """
    _option_inputs(spot, strike, maturity, rate, volatility, dividend, option)
    if maturity == 0 or volatility == 0:
        raise ValueError("Greeks require positive maturity and volatility")
    root = np.sqrt(maturity)
    d1 = (np.log(spot / strike) + (rate - dividend + volatility**2 / 2) * maturity) / (volatility * root)
    d2 = d1 - volatility * root
    dq, dr, density = np.exp(-dividend * maturity), np.exp(-rate * maturity), _STANDARD_NORMAL.pdf(d1)
    gamma = dq * density / (spot * volatility * root)
    vega = spot * dq * density * root
    common_theta = -spot * dq * density * volatility / (2 * root)
    if option == "call":
        delta = dq * _normal_cdf(d1)
        theta = common_theta - rate * strike * dr * _normal_cdf(d2) + dividend * spot * dq * _normal_cdf(d1)
        rho = strike * maturity * dr * _normal_cdf(d2)
    else:
        delta = -dq * _normal_cdf(-d1)
        theta = common_theta + rate * strike * dr * _normal_cdf(-d2) - dividend * spot * dq * _normal_cdf(-d1)
        rho = -strike * maturity * dr * _normal_cdf(-d2)
    return {"price": black_scholes(spot, strike, maturity, rate, volatility, dividend=dividend, option=option),
            "delta": float(delta), "gamma": float(gamma), "vega": float(vega),
            "theta": float(theta), "rho": float(rho)}


def binomial_option_price(spot, strike, maturity, rate, volatility, *, dividend=0.0,
                          option="call", american=False, steps=500) -> float:
    """Cox-Ross-Rubinstein lattice, O(steps^2) time and O(steps) memory.

    American exercise is checked at each grid date. No discrete dividends are
    modeled. Invalid risk-neutral probabilities raise; increase steps if needed.
    """
    _option_inputs(spot, strike, maturity, rate, volatility, dividend, option)
    if not isinstance(steps, (int, np.integer)) or not 1 <= steps <= 10000:
        raise ValueError("steps must be an integer in [1,10000]")
    sign = 1 if option == "call" else -1
    if maturity == 0:
        return float(max(sign * (spot - strike), 0))
    if volatility == 0:
        grid = np.linspace(0, maturity, steps + 1) if american else np.array([maturity])
        payoff = np.maximum(sign * (spot * np.exp((rate - dividend) * grid) - strike), 0)
        return float(np.max(np.exp(-rate * grid) * payoff))
    dt = maturity / steps
    jump = volatility * np.sqrt(dt)
    up, down = np.exp(jump), np.exp(-jump)
    probability = (np.exp((rate - dividend) * dt) - down) / (up - down)
    if not 0 <= probability <= 1:
        raise ValueError("CRR probability outside [0,1]; increase steps or inspect inputs")
    discount = np.exp(-rate * dt)
    stock = spot * np.exp((2 * np.arange(steps + 1) - steps) * jump)
    value = np.maximum(sign * (stock - strike), 0)
    for level in range(steps - 1, -1, -1):
        value = discount * ((1 - probability) * value[:-1] + probability * value[1:])
        if american:
            stock = spot * np.exp((2 * np.arange(level + 1) - level) * jump)
            value = np.maximum(value, np.maximum(sign * (stock - strike), 0))
    return float(value[0])


def monte_carlo_option_price(spot, strike, maturity, rate, volatility, *, dividend=0.0,
                             option="call", simulations=50000, seed=0,
                             antithetic=True, confidence=0.95) -> dict:
    """Risk-neutral European Monte Carlo, exact terminal GBM distribution.

    For antithetic sampling, simulations must be even. Standard error is computed
    over independent PAIR MEANS, not over correlated individual payoffs. The
    confidence interval is a normal approximation for sampling uncertainty only.
    """
    _option_inputs(spot, strike, maturity, rate, volatility, dividend, option)
    if not isinstance(simulations, (int, np.integer)) or simulations < 4:
        raise ValueError("simulations must be an integer >=4")
    if antithetic and simulations % 2:
        raise ValueError("antithetic sampling requires an even simulation count")
    if not 0 < confidence < 1:
        raise ValueError("confidence must be in (0,1)")
    rng = np.random.default_rng(seed)
    draws = simulations // 2 if antithetic else simulations
    z = rng.standard_normal(draws)
    sign = 1 if option == "call" else -1

    def payoff(shock):
        terminal = spot * np.exp((rate - dividend - 0.5 * volatility**2) * maturity
                                 + volatility * np.sqrt(maturity) * shock)
        return np.exp(-rate * maturity) * np.maximum(sign * (terminal - strike), 0)

    estimates = (payoff(z) + payoff(-z)) / 2 if antithetic else payoff(z)
    price = float(estimates.mean())
    se = float(estimates.std(ddof=1) / np.sqrt(draws))
    width = _STANDARD_NORMAL.inv_cdf((1 + confidence) / 2) * se
    return {"price": price, "standard_error": se,
            "confidence_interval": (float(price - width), float(price + width)),
            "confidence": confidence, "simulations": int(simulations), "seed": seed}


def implied_volatility(price, spot, strike, maturity, rate, *, dividend=0.0,
                        option="call", max_volatility=5.0) -> float:
    """European implied volatility by Brent root finding, within explicit bounds.

    No-arbitrage bounds are checked. Prices at the zero-volatility bound return 0;
    a finite max_volatility can make an otherwise valid price unbracketed.
    """
    _option_inputs(spot, strike, maturity, rate, 0, dividend, option)
    if maturity <= 0 or not np.isfinite([price, max_volatility]).all() or price < 0 or max_volatility <= 0:
        raise ValueError("positive maturity/max_volatility and nonnegative price required")
    lower = black_scholes(spot, strike, maturity, rate, 0, dividend=dividend, option=option)
    upper = spot * np.exp(-dividend * maturity) if option == "call" else strike * np.exp(-rate * maturity)
    tolerance = 1e-10 * max(1.0, spot, strike)
    if price < lower - tolerance or price >= upper:
        raise ValueError("price violates finite-volatility European bounds")
    if abs(price - lower) <= tolerance:
        return 0.0
    function = lambda v: black_scholes(spot, strike, maturity, rate, v, dividend=dividend, option=option) - price
    if function(max_volatility) < 0:
        raise ValueError("implied volatility exceeds max_volatility")
    from scipy.optimize import brentq

    return float(brentq(function, 0, max_volatility, xtol=1e-12))


def _cashflows(face, coupon_rate, maturity, frequency):
    if not np.isfinite([face, coupon_rate, maturity]).all() or face <= 0 or coupon_rate < 0 or maturity <= 0:
        raise ValueError("positive face/maturity and nonnegative coupon required")
    if not isinstance(frequency, (int, np.integer)) or frequency < 1:
        raise ValueError("frequency must be a positive integer")
    periods = maturity * frequency
    if not np.isclose(periods, round(periods), rtol=0, atol=1e-9):
        raise ValueError("maturity must contain an integer number of coupon periods")
    n = int(round(periods))
    if n < 1:
        raise ValueError("maturity must include at least one coupon period")
    times = np.arange(1, n + 1, dtype=float)
    cash = np.full(n, face * coupon_rate / frequency)
    cash[-1] += face
    return times, cash


def bond_price(face, coupon_rate, maturity, yield_rate, *, frequency=2) -> float:
    """Fixed coupon bullet bond priced on a coupon date, no accrued interest.

    yield_rate is nominal annual yield compounded frequency times per year.
    Coupons are coupon_rate*face/frequency. No default, calls or irregular stubs.
    """
    periods, cash = _cashflows(face, coupon_rate, maturity, frequency)
    if not np.isfinite(yield_rate) or yield_rate <= -frequency:
        raise ValueError("yield must be greater than -frequency")
    return float(np.sum(cash / (1 + yield_rate / frequency) ** periods))


def bond_yield(price, face, coupon_rate, maturity, *, frequency=2,
                bracket=(-0.1, 2.0)) -> float:
    """Yield to maturity for the bond_price convention, using an explicit bracket.

    No quote conventions or settlement calendars are inferred. Fails when the
    supplied bracket does not contain a root instead of returning a guessed yield.
    """
    _cashflows(face, coupon_rate, maturity, frequency)
    if not np.isfinite(price) or price <= 0:
        raise ValueError("bond price must be positive")
    if len(bracket) != 2 or not np.isfinite(bracket).all() or bracket[0] <= -frequency or bracket[0] >= bracket[1]:
        raise ValueError("invalid yield bracket")
    f = lambda y: bond_price(face, coupon_rate, maturity, y, frequency=frequency) - price
    if f(bracket[0]) * f(bracket[1]) > 0:
        raise ValueError("yield root not bracketed")
    from scipy.optimize import brentq

    return float(brentq(f, *bracket, xtol=1e-12))


def bond_duration(face, coupon_rate, maturity, yield_rate, *, frequency=2) -> dict:
    """Price, Macaulay duration (years), modified duration and yield convexity.

    Convexity is (1/price)*d²price/d(annual nominal yield)², in years².
    """
    periods, cash = _cashflows(face, coupon_rate, maturity, frequency)
    price = bond_price(face, coupon_rate, maturity, yield_rate, frequency=frequency)
    base = 1 + yield_rate / frequency
    pv = cash / base**periods
    macaulay = float(np.sum(periods / frequency * pv) / price)
    convexity = float(np.sum(periods * (periods + 1) * pv) / (price * frequency**2 * base**2))
    return {"price": price, "macaulay_duration": macaulay,
            "modified_duration": macaulay / base, "convexity": convexity}


def forward_price(spot, maturity, rate, *, income_yield=0.0, storage_cost=0.0) -> float:
    """Continuous-carry delivery price S*exp((r+storage-income)*T).

    No convenience yield unless included in income_yield; deterministic funding.
    """
    if not np.isfinite([spot, maturity, rate, income_yield, storage_cost]).all() or spot <= 0 or maturity < 0:
        raise ValueError("finite inputs, positive spot and nonnegative maturity required")
    return float(spot * np.exp((rate + storage_cost - income_yield) * maturity))


def forward_value(spot, delivery_price, maturity, rate, *, income_yield=0.0,
                   quantity=1.0) -> float:
    """Present value of a long forward; quantity may be negative for a short."""
    if not np.isfinite([delivery_price, quantity]).all() or delivery_price <= 0:
        raise ValueError("positive delivery price and finite quantity required")
    fair = forward_price(spot, maturity, rate, income_yield=income_yield)
    return float(quantity * np.exp(-rate * maturity) * (fair - delivery_price))


def fx_forward(spot_domestic_per_foreign, maturity, domestic_rate, foreign_rate) -> float:
    """Covered-interest-parity forward in DOMESTIC currency per one FOREIGN unit.

    Both rates continuously compounded; ignores cross-currency basis and spreads.
    """
    return forward_price(spot_domestic_per_foreign, maturity, domestic_rate, income_yield=foreign_rate)


def fx_option_price(spot_domestic_per_foreign, strike, maturity, domestic_rate,
                    foreign_rate, volatility, *, option="call") -> float:
    """Garman-Kohlhagen price in domestic currency per unit of foreign notional."""
    return black_scholes(spot_domestic_per_foreign, strike, maturity, domestic_rate,
                         volatility, dividend=foreign_rate, option=option)
