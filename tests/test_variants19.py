"""Deterministic signal checks, independent of the trading database and network."""
from copy import deepcopy
import json
import math

import pytest

from learning.variants19 import NAMES, atr, rotation, rsi, signals, stochastic


def bars(prices):
    return [[i * 300, p, i * 300 + 1] for i, p in enumerate(prices, 1)]


def candles(p):
    return [[t, c, max(c, 106), min(c, 99), c, 100] for t, c, _ in bars(p)]


def recovery(last=103.5):
    return [95 + i * .02 for i in range(104)] + [103] * 9 + [101, 100.2, 100., 99.8, 99.7, 99.5, last]


def oscillator_reference(close, high, low, smooth):
    # Full history then convolution, rather than evaluating a short suffix.
    raw = []
    for i in range(13, len(close)):
        bottom = min(low[i - 13:i + 1])
        upper = max(high[i - 13:i + 1])
        raw.append((close[i] - bottom) / (upper - bottom) * 100)
    k = [sum(raw[i:i + smooth]) / smooth for i in range(len(raw) - smooth + 1)]
    d = [sum(k[i:i + 3]) / 3 for i in range(len(k) - 2)]
    return [k[-2], d[-2], k[-1], d[-1]]


def rsi_reference(prices):
    # Closed-form Wilder weights with one equal-weight initial bucket.
    delta = [b - a for a, b in zip(prices, prices[1:])]
    out = []
    for i in range(14, len(prices)):
        w = [(13 / 14)**(i - max(14, j)) for j in range(1, i + 1)]
        ups = sum(max(0., d) * weight for d, weight in zip(delta, w))
        total = sum(abs(d) * weight for d, weight in zip(delta, w))
        out.append(100 * ups / total)
    return out


def test_manual_wilder_initial_seed_and_gap():
    # +2,-1,+1 yields RSI 75; after another loss, positive share is 6/11.
    assert rsi([10, 12, 11, 12, 11], 3) == pytest.approx([75, 600 / 11])
    c = [[0, 10, 12, 9, 11, 1], [300, 14, 15, 14, 14, 1], [600, 13, 13, 12, 13, 1]]
    # True ranges 3, 4, 2. The opening gap must count.
    assert atr(c[:1], 2) is None
    assert atr(c[:2], 2) == 3.5
    assert atr(c, 2) == 2.75
    assert rsi([2.] * 15) == [None]
    assert stochastic([3.] * 25, [3.] * 25, [3.] * 25) is None


def test_manual_fast_and_slow_scales_and_minimum_history():
    p = [2, 4, 6, 8, 10]
    hi, lo = [11] * 5, [1] * 5
    assert stochastic(p, hi, lo, 2, 1, 2) == ((70., 60.), (90., 80.))
    assert stochastic(p, hi, lo, 2, 2, 2) == ((60., 50.), (80., 70.))
    assert stochastic(p[:-1], hi[:-1], lo[:-1], 2, 2, 2) is None


def test_independent_full_history_indicators_and_trace():
    p = [101 + .02 * i + math.sin(i * 1.3) for i in range(120)]
    c = [[t, x, x + .3, x - .2, x, 10] for t, x, _ in bars(p)]
    out = signals(bars(p), c)
    assert tuple(out) == NAMES
    assert len({s["signal_id"] for s in out.values()}) == 8
    assert json.loads(json.dumps(out, allow_nan=False)) == out
    ref = rsi_reference(p)
    assert rsi(p) == pytest.approx(ref)
    for key, smooth in (("fast", 1), ("slow", 3), ("stochrsi", 3)):
        inputs = (ref, ref, ref) if key == "stochrsi" else (p, [x[2] for x in c], [x[3] for x in c])
        expected = oscillator_reference(*inputs, smooth)
        actual = [out[key][field] for field in ("previous_k", "previous_d", "k", "d")]
        assert actual == pytest.approx(expected)
        assert all(0 <= x <= 100 for x in actual)


def test_same_recovery_different_oscillators_no_imputed_ohlcv():
    p = recovery()
    out = signals(bars(p), candles(p))
    assert out["trend"]["buy"] and out["fast"]["buy"] and out["slow"]["buy"]
    assert not out["stochrsi"]["buy"]
    assert not signals(bars(p))["fast"]["valid"]
    assert not signals(bars(p))["slow"]["valid"]
    assert signals(bars(p))["trend"]["atr"] is None
    assert signals(bars(recovery(107)))["stochrsi"]["buy"]
    # Same closes but no prior oversold price. Trend still fires.
    widened = candles(p)
    for row in widened:
        row[3] = 80
    second = signals(bars(p), widened)
    assert second["trend"]["buy"] and not second["fast"]["buy"]
    assert second["trend"]["digest"] != out["trend"]["digest"]
    assert signals(bars([*p, 70]))["trend"]["exit"]


def test_channel_excludes_trigger_and_requires_volumes_if_observed():
    p = [100 + .1 * i for i in range(119)] + [117]
    c = [[t, x, x + .2, x - .1, x, 10] for t, x, _ in bars(p)]
    out = signals(bars(p), c)
    assert not out["breakout"]["buy"]
    assert out["breakout"]["ceiling"] == pytest.approx(112)
    c[-1][-1] = 11
    out = signals(bars(p), c)
    assert out["breakout"]["buy"]
    assert out["regime"]["source"] == "breakout" and out["regime"]["buy"]
    assert out["breakout"]["atr"] > 0
    bare = signals(bars(p))["breakout"]
    assert bare["buy"] and bare["volume_ok"] is None and bare["channel"] == "close_only"
    assert signals(bars([*p, 80]))["breakout"]["exit"]


def test_bands_entry_exit_and_cash_in_ambiguous_regime():
    p = [100 - i % 2 for i in range(118)] + [96, 99]
    out = signals(bars(p))
    assert out["range"]["buy"] and out["range"]["target"] == pytest.approx(99.3)
    assert out["regime"]["source"] == "range" and out["regime"]["max_bars"] == 12
    assert signals(bars([*p, 100]))["range"]["exit"]
    assert signals(bars([*p, 92]))["range"]["exit"]
    assert signals(bars(recovery()))["regime"]["source"] == "cash"


def growth(drift, period=2, n=120):
    p = [100.]
    for i in range(n - 1):
        p.append(p[-1] * math.exp(drift + (.001 if i % period else -.001)))
    return bars(p)


def test_hourly_rotation_controls_and_cash():
    a, b, weak = growth(.002), growth(.006), growth(-.002)
    assert signals(a)["rotation"]["buy"]
    assert rotation({"A": a}) is None
    assert rotation({"A": a, "B": b[:-1]}) is None
    assert rotation({"A": weak, "B": growth(-.001)}) is None
    assert rotation({"A": a, "B": b}) == "B"
    assert rotation({"A": a, "B": b}, held="A") == "A"  # perfect correlation
    assert rotation({"A": a, "B": growth(.0017, 3)}, held="A") == "A"  # band
    assert rotation({"A": a, "B": growth(.006, 3)}, held="A") == "B"
    assert rotation({"B": a, "A": a}) == "A"
    assert rotation({"A": a[:-1], "B": b[:-1]}, held="A") == "A"
    assert rotation({"A": a[:-1], "B": b[:-1]}) is None


def test_asof_expiry_missing_session_duplicate_and_flat():
    p = recovery()
    data = bars(p)
    end = data[-1][0]
    assert signals(data, as_of=end + 1)["trend"]["buy"]
    late = deepcopy(data)
    late[-4][-1] = end + 10
    for sample, at in ((data, end), (data, end + 300), (late, end + 2),
                       (data[:20] + data[21:], None), (data + data[-1:], None),
                       (bars([1] * 120), None), (bars([*p, math.nan]), None),
                       (data[:21], None), ([], None), (None, None)):
        assert all(not s["buy"] and not s["valid"] for s in signals(sample, as_of=at).values())
    assert not signals(data[:24])["trend"]["valid"]
    assert not signals(data[:32])["stochrsi"]["valid"]
    assert not signals(data[:72])["rotation"]["valid"]


def test_bad_candles_cannot_fall_back_to_close_only():
    p = recovery()
    for index, value in ((0, 0), (1, 0), (2, 1), (3, 1e4), (4, 110), (5, -1), (5, math.inf)):
        c = candles(p)
        c[-1][index] = value
        assert all(not s["valid"] for s in signals(bars(p), c).values())
    assert not signals(bars(p), candles(p)[:-1])["trend"]["valid"]


def test_no_future_data_or_mutation():
    p = recovery()
    inputs = bars(p), candles(p)
    original = deepcopy(inputs)
    first = signals(*inputs)
    extended = [*p, 99, 120, 101]
    signals(bars(extended), candles(extended))
    assert inputs == original
    assert signals(bars(extended)[:120], candles(extended)[:120]) == first
    assert not signals(bars(extended), as_of=inputs[0][-1][-1])["trend"]["valid"]
