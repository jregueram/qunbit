"""Causal price analytics. Input timestamps denote CLOSED bars.

Every rolling statistic is trailing. Confirmed pivots appear when confirmation
becomes available, never retrospectively on the pivot candle. These features
describe observations; they are not validated return forecasts.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import numpy as np
import pandas as pd

OHLCV = ("open", "high", "low", "close", "volume")


def _window(value: int, name: str = "window") -> int:
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return int(value)


def validate_ohlcv(data: pd.DataFrame) -> pd.DataFrame:
    """Return a numeric copy, rejecting ambiguous ordering and invalid candles."""
    if not isinstance(data, pd.DataFrame) or data.empty:
        raise ValueError("a nonempty OHLCV DataFrame is required")
    missing = set(OHLCV) - set(data.columns)
    if missing:
        raise ValueError(f"missing OHLCV columns: {sorted(missing)}")
    if not data.index.is_monotonic_increasing or not data.index.is_unique:
        raise ValueError("bars must have a unique, increasing index")
    result = data.copy()
    result[list(OHLCV)] = result[list(OHLCV)].astype(float)
    values = result[list(OHLCV)].to_numpy()
    if not np.isfinite(values).all():
        raise ValueError("OHLCV values must be finite; clean missing data explicitly")
    if (result[["open", "high", "low", "close"]] <= 0).any().any():
        raise ValueError("prices must be positive")
    if (result.volume < 0).any():
        raise ValueError("volume cannot be negative")
    if (result.high < result[["open", "close", "low"]].max(axis=1)).any():
        raise ValueError("high is below a candle price")
    if (result.low > result[["open", "close", "high"]].min(axis=1)).any():
        raise ValueError("low is above a candle price")
    return result


def sma(close: pd.Series, window: int = 20) -> pd.Series:
    return close.rolling(_window(window), min_periods=window).mean()


def ema(close: pd.Series, span: int = 20) -> pd.Series:
    return close.ewm(span=_window(span, "span"), adjust=False, min_periods=span).mean()


def rsi(close: pd.Series, window: int = 14) -> pd.Series:
    """Wilder-style exponentially smoothed RSI; flat prices have RSI 50."""
    window = _window(window)
    change = close.diff()
    gain = change.clip(lower=0).ewm(alpha=1 / window, adjust=False, min_periods=window).mean()
    loss = (-change.clip(upper=0)).ewm(alpha=1 / window, adjust=False, min_periods=window).mean()
    result = 100 - 100 / (1 + gain / loss.replace(0, np.nan))
    result = result.mask((loss == 0) & (gain > 0), 100.0)
    return result.mask((loss == 0) & (gain == 0), 50.0).rename("rsi")


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    if _window(fast) >= _window(slow):
        raise ValueError("MACD fast must be smaller than slow")
    line = ema(close, fast) - ema(close, slow)
    signal_line = ema(line, signal)
    return pd.DataFrame({"macd": line, "macd_signal": signal_line,
                         "macd_hist": line - signal_line})


def bollinger_bands(close: pd.Series, window: int = 20, deviations: float = 2.0) -> pd.DataFrame:
    if not math.isfinite(deviations) or deviations <= 0:
        raise ValueError("deviations must be positive")
    middle = sma(close, window)
    std = close.rolling(window, min_periods=window).std(ddof=0)
    return pd.DataFrame({"bb_middle": middle, "bb_lower": middle - deviations * std,
                         "bb_upper": middle + deviations * std,
                         "bb_width": 2 * deviations * std / middle.replace(0, np.nan)})


def atr(data: pd.DataFrame, window: int = 14) -> pd.Series:
    previous = data.close.shift(1)
    true_range = pd.concat([data.high - data.low, (data.high - previous).abs(),
                            (data.low - previous).abs()], axis=1).max(axis=1)
    return true_range.ewm(alpha=1 / _window(window), adjust=False,
                          min_periods=window).mean().rename("atr")


def vwap(data: pd.DataFrame, window: int | None = None, session: bool = True) -> pd.Series:
    """Typical-price VWAP, reset each index-calendar day by default.

    Index timezone defines the day; exchange-session calendars are not inferred.
    A zero-volume window returns NaN rather than an invented price.
    """
    pv = (data.high + data.low + data.close) / 3 * data.volume
    if window is not None:
        window = _window(window)
        numerator = pv.rolling(window, min_periods=window).sum()
        denominator = data.volume.rolling(window, min_periods=window).sum()
    elif session and isinstance(data.index, pd.DatetimeIndex):
        day = data.index.normalize()
        numerator, denominator = pv.groupby(day).cumsum(), data.volume.groupby(day).cumsum()
    else:
        numerator, denominator = pv.cumsum(), data.volume.cumsum()
    return (numerator / denominator.replace(0, np.nan)).rename("vwap")


def momentum(close: pd.Series, window: int = 10) -> pd.Series:
    return close.pct_change(_window(window), fill_method=None).rename("momentum")


def support_resistance(data: pd.DataFrame, window: int = 20) -> pd.DataFrame:
    """Prior-bar channel; current-bar breakout cannot move its own threshold."""
    window = _window(window)
    return pd.DataFrame({"support": data.low.shift(1).rolling(window).min(),
                         "resistance": data.high.shift(1).rolling(window).max()})


def fibonacci_levels(data: pd.DataFrame, window: int = 60) -> pd.DataFrame:
    levels = support_resistance(data, window)
    width = levels.resistance - levels.support
    return pd.DataFrame({f"fib_{int(round(ratio * 1000))}": levels.resistance - width * ratio
                         for ratio in (0.0, 0.236, 0.382, 0.5, 0.618, 0.786, 1.0)})


def candlestick_patterns(data: pd.DataFrame) -> pd.DataFrame:
    """Geometric pattern flags, not statistically calibrated trading signals."""
    body = (data.close - data.open).abs()
    spread = (data.high - data.low).replace(0, np.nan)
    lower = data[["open", "close"]].min(axis=1) - data.low
    upper = data.high - data[["open", "close"]].max(axis=1)
    bullish = data.close > data.open
    bearish = data.close < data.open
    return pd.DataFrame({
        "doji": (body <= spread * .1).fillna(False),
        "hammer": ((lower >= 2 * body) & (upper <= spread * .2) & (body > 0)).fillna(False),
        "shooting_star": ((upper >= 2 * body) & (lower <= spread * .2) & (body > 0)).fillna(False),
        "bullish_engulfing": (bullish & bearish.shift(1, fill_value=False)
                              & (data.open <= data.close.shift(1))
                              & (data.close >= data.open.shift(1))),
        "bearish_engulfing": (bearish & bullish.shift(1, fill_value=False)
                              & (data.open >= data.close.shift(1))
                              & (data.close <= data.open.shift(1))),
    })


def confirmed_pivots(series: pd.Series, left: int = 3, right: int = 3) -> pd.DataFrame:
    """A pivot at t-right is exposed at t only; ties are not pivots."""
    left, right = _window(left, "left"), _window(right, "right")
    lows = pd.Series(np.nan, index=series.index, dtype=float)
    highs = lows.copy()
    values = series.to_numpy(dtype=float)
    for now in range(left + right, len(values)):
        pivot = now - right
        surrounding = np.concatenate((values[pivot-left:pivot], values[pivot+1:now+1]))
        if not np.isfinite(values[pivot]) or not np.isfinite(surrounding).all():
            continue
        if values[pivot] < surrounding.min():
            lows.iloc[now] = values[pivot]
        if values[pivot] > surrounding.max():
            highs.iloc[now] = values[pivot]
    return pd.DataFrame({"pivot_low": lows, "pivot_high": highs})


def divergences(close: pd.Series, oscillator: pd.Series | None = None,
                left: int = 3, right: int = 3) -> pd.DataFrame:
    if oscillator is None:
        oscillator = rsi(close)
    if not oscillator.index.equals(close.index):
        raise ValueError("oscillator index must exactly match prices")
    pivots = confirmed_pivots(close, left, right)
    result = pd.DataFrame(False, index=close.index,
                          columns=["bullish_divergence", "bearish_divergence"])
    previous: dict[str, tuple[float, float]] = {}
    for now in range(left + right, len(close)):
        value = float(oscillator.iloc[now-right])
        if not np.isfinite(value):
            continue
        for kind, column in (("pivot_low", "bullish_divergence"),
                             ("pivot_high", "bearish_divergence")):
            price = pivots[kind].iloc[now]
            if pd.isna(price):
                continue
            old = previous.get(kind)
            if old:
                result.loc[result.index[now], column] = bool(
                    (price < old[0] and value > old[1]) if kind == "pivot_low"
                    else (price > old[0] and value < old[1]))
            previous[kind] = (float(price), value)
    return result


def anomalies(data: pd.DataFrame, window: int = 30, threshold: float = 3.0) -> pd.DataFrame:
    """Z-scores against historical observations excluding the scored bar."""
    _window(window)
    if not math.isfinite(threshold) or threshold <= 0:
        raise ValueError("threshold must be positive")
    returns = np.log(data.close).diff()
    volume = np.log1p(data.volume)
    output = {}
    for name, series in (("return", returns), ("volume", volume)):
        history = series.shift(1).rolling(window, min_periods=window)
        std = history.std(ddof=0).replace(0, np.nan)
        score = (series - history.mean()) / std
        output[f"{name}_zscore"] = score
        output[f"{name}_anomaly"] = score.abs().gt(threshold)
    return pd.DataFrame(output)


def market_regimes(data: pd.DataFrame, window: int = 20,
                   periods_per_year: float = 252.0) -> pd.DataFrame:
    window = _window(window)
    if not math.isfinite(periods_per_year) or periods_per_year <= 0:
        raise ValueError("periods_per_year must be positive")
    movement = data.close.diff()
    efficiency = (data.close - data.close.shift(window)).abs() / movement.abs().rolling(window).sum().replace(0, np.nan)
    efficiency = efficiency.mask(movement.abs().rolling(window).sum() == 0, 0)
    volatility = np.log(data.close).diff().rolling(window).std(ddof=0) * np.sqrt(periods_per_year)
    normal_vol = volatility.shift(1).rolling(window, min_periods=window).median()
    direction = data.close - ema(data.close, window)
    regime = pd.Series("range", index=data.index, dtype=object)
    regime = regime.mask((efficiency >= .3) & (direction > 0), "uptrend")
    regime = regime.mask((efficiency >= .3) & (direction < 0), "downtrend")
    regime = regime.mask((normal_vol > 0) & (volatility > normal_vol * 1.75), "high_volatility")
    regime = regime.mask(efficiency.isna() | direction.isna() | volatility.isna(), "warming_up")
    return pd.DataFrame({"efficiency_ratio": efficiency, "realized_volatility": volatility,
                         "regime": regime})


def compute_indicators(data: pd.DataFrame, config: Mapping | None = None) -> pd.DataFrame:
    """Compute supported analytics with causal warm-up NaNs left intact."""
    cfg = dict(config or {})
    allowed = {"sma_window", "ema_fast", "ema_slow", "rsi_window", "atr_window",
               "bb_window", "momentum_window", "channel_window", "fib_window",
               "anomaly_window", "regime_window", "periods_per_year"}
    if set(cfg) - allowed:
        raise ValueError(f"unknown indicator settings: {sorted(set(cfg)-allowed)}")
    result = validate_ohlcv(data)
    result["sma"] = sma(result.close, cfg.get("sma_window", 20))
    result["ema_fast"] = ema(result.close, cfg.get("ema_fast", 12))
    result["ema_slow"] = ema(result.close, cfg.get("ema_slow", 26))
    result["rsi"] = rsi(result.close, cfg.get("rsi_window", 14))
    result["atr"] = atr(result, cfg.get("atr_window", 14))
    result["vwap"] = vwap(result)
    result["momentum"] = momentum(result.close, cfg.get("momentum_window", 10))
    frames = [result, macd(result.close), bollinger_bands(result.close, cfg.get("bb_window", 20)),
              support_resistance(result, cfg.get("channel_window", 20)),
              fibonacci_levels(result, cfg.get("fib_window", 60)), candlestick_patterns(result),
              divergences(result.close, result.rsi), anomalies(result, cfg.get("anomaly_window", 30)),
              market_regimes(result, cfg.get("regime_window", 20), cfg.get("periods_per_year", 252))]
    computed = pd.concat(frames, axis=1)
    if computed.columns.duplicated().any():
        raise ValueError("input columns conflict with computed indicator names")
    return computed


def resample_ohlcv(data: pd.DataFrame, rule: str, as_of=None,
                   expected_source_interval: str | None = None) -> pd.DataFrame:
    """Aggregate CLOSED bars into completed higher-timeframe bars.

    Index labels are closing times; intervals are (previous boundary, boundary].
    Supplying expected_source_interval also rejects buckets with missing bars.
    Without it, completeness of input history remains the caller's responsibility.
    """
    data = validate_ohlcv(data)
    if not isinstance(data.index, pd.DatetimeIndex):
        raise ValueError("resampling requires a DatetimeIndex of bar closing times")
    cutoff = data.index[-1] if as_of is None else pd.Timestamp(as_of)
    cutoff = min(cutoff, data.index[-1])
    known = data.loc[data.index <= cutoff]
    output = known.resample(rule, label="right", closed="right").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
    output = output.loc[output.index <= cutoff].dropna(subset=["open", "close"])
    if expected_source_interval is not None:
        ratio = pd.Timedelta(rule) / pd.Timedelta(expected_source_interval)
        if ratio < 1 or not float(ratio).is_integer():
            raise ValueError("target timeframe must be an integer multiple of source interval")
        counts = known.close.resample(rule, label="right", closed="right").count()
        output = output.loc[counts.reindex(output.index) == int(ratio)]
    return output


def align_completed_timeframes(base: pd.DataFrame, higher: pd.DataFrame,
                               suffix: str = "_higher") -> pd.DataFrame:
    """Backward-only join on availability (bar close) time. Never backfills."""
    for frame in (base, higher):
        if not isinstance(frame.index, pd.DatetimeIndex):
            raise ValueError("both frames require DatetimeIndex close timestamps")
        if not frame.index.is_monotonic_increasing or not frame.index.is_unique:
            raise ValueError("timeframe indexes must be unique and increasing")
    renamed = higher.add_suffix(suffix)
    if set(renamed.columns) & set(base.columns):
        raise ValueError("higher-timeframe names collide with base columns")
    return pd.merge_asof(base, renamed, left_index=True, right_index=True,
                         direction="backward", allow_exact_matches=True)


def multi_timeframe_features(data: pd.DataFrame, rules: Sequence[str] = ("1h", "1D"),
                             columns: Sequence[str] = ("rsi", "ema_fast", "ema_slow")) -> pd.DataFrame:
    result = compute_indicators(data)
    for rule in rules:
        bars = resample_ohlcv(data, rule)
        if bars.empty:
            for name in columns:
                result[f"{name}_{rule}"] = np.nan
            continue
        higher = compute_indicators(bars)
        missing = set(columns) - set(higher.columns)
        if missing:
            raise ValueError(f"unknown higher-timeframe indicators: {sorted(missing)}")
        result = align_completed_timeframes(result, higher[list(columns)], suffix=f"_{rule}")
    return result
