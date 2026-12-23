"""One-market, delayed-label Bernoulli forecaster for public Kraken prints.

A worker owns one state per instrument and checks the source symbol, coverage
(ok from kraken_prints22.read), receipts and chronology. A print row alone has
no symbol. At decision time persist x, forecast(s, x), baseline(s), and the
evidence identifier. Only once an independent later bid in that market can
price the full lot after all costs, submit positive=(net > 0). Missing labels
are never losses or training examples. Deliver outcomes in forecast order.
There is no wallet, networking, clock access, storage or order API here.
"""
from math import exp, fsum, isclose, isfinite, tanh

from learning import kraken_prints22 as tape


VERSION = "tape24.1"
BINS = 10
RATE = .08
DECAY = .001


def _check(ok, reason):
    if not ok:
        raise ValueError(reason)


def _finite(n):
    return type(n) in (float, int) and -1e250 < n < 1e250 and isfinite(n)


def _interval(start, end):
    _check(_finite(start) and _finite(end) and 0 <= start < end < 10_000_000_000
           and tape._nanos(end) - tape._nanos(start) <= 300 * tape.NS, "interval")


def features(rows, start, end):
    """Use only (start, end] rows [seconds, price, size, b/s, trade_id].

    n counts unique executions. volume is base units and notional is quote
    units. buy_fraction and imbalance use traded base size, not book depth.
    return_bps and range_bps use the first print as denominator.
    last_vs_vwap_bps compares the last print to the volume-weighted price.
    Ties in exchange time are allowed, IDs must ascend but may skip values.
    Invalid intervals are rejected as a unit, without skipping bad rows.
    """
    _interval(start, end)
    _check(type(rows) in (list, tuple) and 2 <= len(rows) <= tape.MAX_PAGES * tape.COUNT,
           "sample_size")
    previous_id = 0
    previous_at = start
    prices, volumes, buys = [], [], []
    for row in rows:
        _check(type(row) in (list, tuple) and len(row) == 5, "row")
        stamp, price, size, side, ident = row
        _check(_finite(stamp) and start < stamp <= end and previous_at <= stamp, "time")
        _check(type(ident) is int and previous_id < ident < 2**63, "trade_id")
        _check(tape._number(price) and tape._number(size), "amount")
        _check(side in ("b", "s"), "side")
        prices.append(float(price))
        volumes.append(float(size))
        if side == "b":
            buys.append(volumes[-1])
        previous_at, previous_id = stamp, ident
    volume = fsum(volumes)
    notional = fsum(p*q for p, q in zip(prices, volumes))
    fraction = fsum(buys) / volume
    vwap = notional / volume
    return dict(n=len(rows), start=start, end=end, first_id=rows[0][4], last_id=previous_id,
                buy_fraction=fraction, imbalance=2*fraction-1, volume=volume, notional=notional,
                vwap=vwap, last=prices[-1], return_bps=10_000*(prices[-1]/prices[0]-1),
                range_bps=10_000*((max(prices)-min(prices))/prices[0]),
                last_vs_vwap_bps=10_000*(prices[-1]/vwap-1))


def _vector(x):
    _interval(x["start"], x["end"])
    _check(type(x["n"]) is int and x["n"] >= 2 and
           type(x["first_id"]) is int and type(x["last_id"]) is int and
           0 < x["first_id"] < x["last_id"] < 2**63, "identity")
    _check(all(_finite(x[k]) for k in ("buy_fraction", "imbalance", "volume", "notional",
                                      "vwap", "last", "return_bps", "range_bps",
                                      "last_vs_vwap_bps")), "nonfinite")
    _check(-1 <= x["imbalance"] <= 1 and x["imbalance"] == 2*x["buy_fraction"]-1 and
           min(x["volume"], x["notional"], x["vwap"], x["last"]) > 0 and
           x["range_bps"] >= 0, "features")
    return (1., x["imbalance"], tanh(x["return_bps"]/25),
            tanh(x["last_vs_vwap_bps"]/25), tanh(x["range_bps"]/50))


def state():
    """Serializable. Brier scores and expected calibration error are running means.

    Each fixed decile holds count n, positives and sum of predicted probabilities.
    Scores are undefined until at least one verified outcome has matured.
    """
    return dict(version=VERSION, n=0, positives=0, last_end=None, weights=[0.] * 5,
                brier=None, baseline_brier=None, ece=None,
                calibration=[dict(n=0, positives=0, prob_sum=0.) for _ in range(BINS)])


def _validate(s):
    _check(s["version"] == VERSION and type(s["n"]) is int and
           type(s["positives"]) is int and 0 <= s["positives"] <= s["n"] and
           len(s["weights"]) == 5 and all(_finite(w) for w in s["weights"]), "state")


def baseline(s):
    """Past outcomes only. Save this alongside forecast for delayed scoring."""
    _validate(s)
    return (s["positives"] + 1) / (s["n"] + 2)


def forecast(s, x):
    """Bounded logistic prediction, without changing either input."""
    _validate(s)
    z = fsum(w*v for w, v in zip(s["weights"], _vector(x)))
    return 1. / (1. + exp(-max(-30., min(30., z))))


def update(s, x, prob, positive, control=None):
    """Score the saved prediction, then take one regularized logistic SGD step.

    If more than one forecast is outstanding, supply the saved baseline as
    control. Four arguments are for a sequential forecast/label loop only.
    Replaying the same window or going backwards must not double-train.
    """
    _validate(s)
    values = _vector(x)
    _check(s["last_end"] is None or s["last_end"] < x["end"], "out_of_order")
    _check(type(positive) is bool, "missing_label")
    _check(_finite(prob) and 0 <= prob <= 1, "prediction")
    if control is None:
        _check(isclose(prob, forecast(s, x), rel_tol=0, abs_tol=1e-12), "missing_control")
        control = baseline(s)
    _check(_finite(control) and 0 <= control <= 1, "baseline")
    n = s["n"] + 1
    target = int(positive)
    bins = [dict(b) for b in s["calibration"]]
    _check(len(bins) == BINS and sum(b["n"] for b in bins) == n-1, "calibration")
    bucket = bins[min(BINS-1, int(prob*BINS))]
    bucket["n"] += 1
    bucket["positives"] += target
    bucket["prob_sum"] += prob
    ece = fsum(abs(b["positives"]-b["prob_sum"]) for b in bins)/n
    weights = [w + RATE*((target-prob)*v - (DECAY*w if i else 0.))
               for i, (w, v) in enumerate(zip(s["weights"], values))]
    s.update(n=n, positives=s["positives"]+target, last_end=x["end"], weights=weights,
             brier=((s["brier"] or 0.)*(n-1)+(target-prob)**2)/n,
             baseline_brier=((s["baseline_brier"] or 0.)*(n-1)+(target-control)**2)/n,
             calibration=bins, ece=ece)
