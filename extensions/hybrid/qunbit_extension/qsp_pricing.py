"""European options via a local statevector Hadamard test of coherent QSP branches."""
from math import ceil, comb, exp, log2, sqrt

import numpy as np
from numpy.polynomial import chebyshev

from .contracts import utc
from .valuation import black_scholes


def _hadamard_probability(x, probabilities, coefficients):
    """Prepare a scenario and polynomial-term register and interfere SELECT with I.

    Term k applies sign(c[k]) W(x)^k to a signal qubit. The zero-to-zero
    amplitude is sign(c[k]) T_k(x). Each application is a QSP signal gate
    with zero phase; a coherent linear combination supplies general parity.
    """
    scale = float(np.abs(coefficients).sum())
    if scale == 0:
        return .5, scale
    amplitudes = np.sqrt(np.abs(coefficients)[:, None] * probabilities[None, :] / scale)
    state0 = amplitudes.astype(complex)
    state1 = np.zeros_like(state0)
    mixing = 1j * np.sqrt(np.maximum(0, 1 - x*x))
    for level in range(1, len(coefficients)):
        a, b = state0[level:], state1[level:]
        state0[level:], state1[level:] = x*a + mixing*b, mixing*a + x*b
    signs = np.sign(coefficients)[:, None]
    # The unmodified arm is |prepared,0>. After the final Hadamard the
    # control-zero amplitudes are half the sum of the initial and SELECT arms.
    p0 = float((np.abs(amplitudes + signs*state0)**2 + np.abs(signs*state1)**2).sum()/4)
    return min(1., max(0., p0)), scale


def european_qsp(*, spot, strike, observed_at, as_of, expires_at, volatility, rate,
                 dividend=0., option="call", steps=32, degree=16, shots=4096, seed=0):
    """Inputs (spot, rates and volatility) must share the declared information cutoff."""
    known, cutoff, expiry = map(utc, (observed_at, as_of, expires_at))
    if known > cutoff or expiry <= cutoff:
        raise ValueError("Inputs must be known by the valuation time and maturity must be later")
    if not all(np.isfinite(v) for v in (spot,strike,rate,dividend,volatility)):
        raise ValueError("Non-finite market parameter")
    if not (spot > 0 and strike > 0 and volatility > 0 and option in {"put", "call"}):
        raise ValueError("Positive spot, strike and volatility required for a European call or put")
    for value, low, high in ((steps,1,128),(degree,1,64),(shots,1,1000000),(seed,0,2**32-1)):
        if type(value) is not int or not low <= value <= high:
            raise ValueError("Invalid local simulation budget")
    years = (expiry-cutoff).total_seconds()/(365*86400)
    dt = years/steps
    width = volatility * sqrt(dt)
    if (width*steps > 200 or abs(rate)*years > 200 or abs(dividend)*years > 200
            or abs((rate-dividend)*dt) >= width):
        raise ValueError("CRR grid or parameters outside the feasible numerical range")
    up_probability = float(np.expm1((rate-dividend)*dt + width) / np.expm1(2*width))
    indexes = np.arange(steps+1)
    nodes = spot * np.exp((2*indexes - steps)*width)
    if not np.all(np.isfinite(nodes)) or nodes[-1] <= nodes[0]:
        raise ValueError("Terminal grid cannot be represented")
    probabilities = np.array([comb(steps,k) * up_probability**k * (1-up_probability)**(steps-k)
                              for k in range(steps+1)])
    probabilities /= probabilities.sum()
    low, high = float(nodes[0]), float(nodes[-1])
    x = 2*((nodes-low)/(high-low)) - 1
    sign = 1 if option == "call" else -1
    def payoff(z):
        return np.maximum(sign*((1-z)*low/2 + (1+z)*high/2 - strike), 0.)
    coefficients = chebyshev.chebinterpolate(payoff, degree)
    p0, scale = _hadamard_probability(x, probabilities, coefficients)
    discount = exp(-rate*years)
    exact_payoff = np.maximum(sign*(nodes-strike), 0.)
    reference = float(discount*(probabilities @ exact_payoff))
    exact_readout = discount*scale*(2*p0-1)
    count = int(np.random.default_rng(seed).binomial(shots,p0))
    sampled = discount*scale*(2*count/shots-1)
    # Hoeffding for independent simulated binary readouts; grid and interpolation
    # errors are separate. This does not describe the calibration of the market model.
    half_width = 2*discount*scale*sqrt(np.log(40)/(2*shots))
    bs = black_scholes(spot,strike,years,rate,volatility,dividend=dividend,option=option)
    return {
        "method": "LCU_Chebyshev_QSP_Hadamard_test", "backend": "numpy_statevector_cpu",
        "physical_qpu": False, "option": option, "observed_at": known.isoformat(),
        "as_of": cutoff.isoformat(), "expires_at": expiry.isoformat(), "day_count": "ACT/365F",
        "parameters": dict(spot=spot,strike=strike,rate=rate,dividend=dividend,volatility=volatility),
        "qsp_price": exact_readout, "sample_price": sampled, "binomial_reference": reference,
        "black_scholes_reference": bs, "probability_zero": p0, "observed_zeros": count,
        "shots": shots, "seed": seed, "sampling_half_width_95": half_width,
        "discounted_grid_max_payoff_error": float(discount*np.max(np.abs(chebyshev.chebval(x,coefficients)-exact_payoff))),
        "qsp_minus_binomial": exact_readout-reference, "binomial_minus_black_scholes": reference-bs,
        "sample_minus_qsp": sampled-exact_readout, "degree": degree, "lattice_steps": steps,
        "logical_qubits": 2 + ceil(log2(steps+1)) + ceil(log2(degree+1)),
        "state_preparation": "exact classical CRR and coefficient amplitudes; ideal SELECT",
        "normalization": scale, "execution_authorized": False,
    }
