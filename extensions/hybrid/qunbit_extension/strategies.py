"""Transparent research strategies producing proposals, never broker orders.

Strategies consume CLOSED bars. Strength is a heuristic, not a probability.
Portfolio/risk approval, fees, short availability and execution belong upstream.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from collections.abc import Mapping
import math
from typing import Any
import numpy as np
import pandas as pd

from .indicators import (validate_ohlcv, ema, rsi, bollinger_bands,
                         momentum as momentum_indicator)

STRATEGY_NAMES = ("trend", "mean_reversion", "momentum", "pairs", "statistical_arbitrage",
                  "dca", "grid", "market_making")


@dataclass(frozen=True)
class TradeProposal:
    strategy: str
    symbol: str
    side: str
    as_of: str
    reference_price: float
    reason: str
    quantity: float | None = None
    order_type: str = "market"
    limit_price: float | None = None
    strength: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)
    status: str = "research_proposal_requires_risk_approval"

    def __post_init__(self):
        if self.side not in {"buy", "sell"}:
            raise ValueError("proposal side must be buy or sell")
        if not self.symbol or not math.isfinite(self.reference_price) or self.reference_price <= 0:
            raise ValueError("a symbol and positive finite reference price are required")
        if self.quantity is not None and (not math.isfinite(self.quantity) or self.quantity <= 0):
            raise ValueError("quantity must be positive when supplied")
        if self.order_type not in {"market", "limit"}:
            raise ValueError("unsupported order type")
        if self.order_type == "limit" and (self.limit_price is None
                or not math.isfinite(self.limit_price) or self.limit_price <= 0):
            raise ValueError("limit orders require a positive finite limit price")
        if not math.isfinite(self.strength) or not 0 <= self.strength <= 1:
            raise ValueError("strength must be between zero and one")

    def to_dict(self) -> dict:
        return asdict(self)


def _positive(params, name, default=None):
    value = params.get(name, default)
    if value is None or isinstance(value, bool):
        raise ValueError(f"{name} is required and must be positive")
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return value


def _integer(params, name, default):
    value = params.get(name, default)
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return int(value)


def _nonnegative(params, name, default=0.0):
    value = float(params.get(name, default))
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and nonnegative")
    return value


def generate_signals(data: pd.DataFrame, strategy: str, params: Mapping | None = None,
                     symbol: str = "UNKNOWN") -> list[TradeProposal]:
    """Evaluate one strategy at the final completed bar, without side effects.

    Empty results mean no signal or insufficient history. Unknown strategies and
    invalid parameters raise ValueError. Parameters for capital-sensitive quote
    strategies include explicit ``cash``, ``inventory`` and ``quantity``.
    """
    data = validate_ohlcv(data)
    p = dict(params or {})
    if strategy not in STRATEGY_NAMES:
        raise ValueError(f"unknown strategy {strategy!r}; choose from {STRATEGY_NAMES}")
    price = float(data.close.iloc[-1])
    as_of = str(data.index[-1])

    def proposal(side, reason, **kwargs):
        return TradeProposal(strategy=strategy, symbol=symbol, side=side, as_of=as_of,
                             reference_price=price, reason=reason, **kwargs)

    if strategy == "trend":
        fast, slow = _integer(p, "fast", 12), _integer(p, "slow", 26)
        if fast >= slow:
            raise ValueError("fast must be smaller than slow")
        difference = ema(data.close, fast) - ema(data.close, slow)
        if len(difference) < 2 or difference.iloc[-2:].isna().any():
            return []
        before, current = difference.iloc[-2:]
        if before <= 0 < current:
            return [proposal("buy", "fast EMA crossed above slow EMA", strength=.5)]
        if before >= 0 > current:
            return [proposal("sell", "fast EMA crossed below slow EMA", strength=.5)]
        return []

    if strategy == "mean_reversion":
        window = _integer(p, "window", 20)
        lower_rsi, upper_rsi = float(p.get("rsi_low", 30)), float(p.get("rsi_high", 70))
        if not 0 <= lower_rsi < upper_rsi <= 100:
            raise ValueError("RSI thresholds must satisfy 0 <= low < high <= 100")
        bands = bollinger_bands(data.close, window, _positive(p, "deviations", 2))
        oscillator = float(rsi(data.close, _integer(p, "rsi_window", 14)).iloc[-1])
        if np.isnan(oscillator) or bands.iloc[-1].isna().any():
            return []
        if price < bands.bb_lower.iloc[-1] and oscillator < lower_rsi:
            return [proposal("buy", "close below lower band with low RSI", strength=.5,
                              metadata={"rsi": oscillator})]
        if price > bands.bb_upper.iloc[-1] and oscillator > upper_rsi:
            return [proposal("sell", "close above upper band with high RSI", strength=.5,
                              metadata={"rsi": oscillator})]
        return []

    if strategy == "momentum":
        lookback = _integer(p, "lookback", 20)
        threshold = _positive(p, "threshold", .03)
        change = float(momentum_indicator(data.close, lookback).iloc[-1])
        if np.isnan(change) or abs(change) < threshold:
            return []
        return [proposal("buy" if change > 0 else "sell", "trailing return exceeded threshold",
                         strength=min(abs(change) / (threshold * 3), 1),
                         metadata={"lookback": lookback, "trailing_return": change})]

    if strategy in {"pairs", "statistical_arbitrage"}:
        peer = p.get("peer_prices")
        peer_symbol = p.get("peer_symbol")
        if not isinstance(peer, pd.Series) or not peer_symbol or peer_symbol == symbol:
            raise ValueError("pairs requires peer_prices Series and a distinct peer_symbol")
        if not peer.index.is_monotonic_increasing or not peer.index.is_unique:
            raise ValueError("peer index must be unique and increasing")
        paired = pd.concat([data.close.rename("x"), peer.rename("y")], axis=1, join="inner")
        # A stale peer must never generate a present-day trade using old data.
        if paired.empty or paired.index[-1] != data.index[-1]:
            return []
        if not np.isfinite(paired.to_numpy()).all() or (paired <= 0).any().any():
            raise ValueError("paired prices must be finite and positive")
        window = _integer(p, "window", 60)
        if window < 3:
            raise ValueError("pairs window must be at least three")
        if len(paired) < window + 1:
            return []
        training = paired.iloc[-window-1:-1]  # excludes the bar being scored
        y_variance = float(training.y.var(ddof=0))
        if y_variance <= 1e-14:
            return []
        beta = float(np.cov(training.x, training.y, ddof=0)[0, 1] / y_variance)
        if beta <= 0:
            return []  # this simple hedged implementation requires positive beta
        history = training.x - beta * training.y
        sd = float(history.std(ddof=0))
        if sd <= 1e-14:
            return []
        spread = float(paired.x.iloc[-1] - beta * paired.y.iloc[-1])
        zscore = (spread - float(history.mean())) / sd
        entry = _positive(p, "entry_z", 2)
        if abs(zscore) < entry:
            return []
        units = _positive(p, "quantity", 1)
        side = "sell" if zscore > 0 else "buy"
        metadata = {"hedge_ratio": beta, "spread_zscore": zscore,
                    "basket": f"{symbol}:{peer_symbol}:{as_of}",
                    "requires_atomic_basket_risk_check": True,
                    "cointegration_verified": False,
                    "warning": "correlation and a spread z-score do not establish cointegration"}
        first = proposal(side, "spread deviates from prior-window relationship", quantity=units,
                         strength=min(abs(zscore) / (entry * 2), 1), metadata=metadata)
        second = TradeProposal(strategy=strategy, symbol=str(peer_symbol),
                    side="buy" if side == "sell" else "sell", as_of=as_of,
                    reference_price=float(paired.y.iloc[-1]), quantity=units * beta,
                    reason="paired hedge leg; submit only after basket risk approval",
                    strength=first.strength, metadata=metadata.copy())
        return [first, second]

    if strategy == "dca":
        interval = _integer(p, "interval_bars", 20)
        budget = _positive(p, "budget")
        offset = p.get("bar_offset", 0)
        if isinstance(offset, bool) or not isinstance(offset, (int, np.integer)) or offset < 0:
            raise ValueError("bar_offset must be a nonnegative integer")
        if (len(data) - 1 + int(offset)) % interval:
            return []
        return [proposal("buy", "scheduled fixed-budget accumulation", quantity=budget / price,
                          metadata={"budget_before_fees": budget, "interval_bars": interval,
                                    "requires_external_schedule_deduplication": True})]

    quantity = _positive(p, "quantity")
    cash, inventory = _nonnegative(p, "cash"), _nonnegative(p, "inventory")
    if strategy == "grid":
        lower, upper = _positive(p, "lower"), _positive(p, "upper")
        levels = _integer(p, "levels", 10)
        if lower >= upper or levels < 2:
            raise ValueError("grid requires lower < upper and at least two levels")
        grid = np.linspace(lower, upper, levels)
        below, above = grid[grid < price], grid[grid > price]
        # Outside the declared range, do not silently extend the grid.
        if not lower <= price <= upper:
            return []
        bid = float(below[-1]) if len(below) else None
        ask = float(above[0]) if len(above) else None
        metadata = {"grid_lower": lower, "grid_upper": upper, "levels": levels,
                    "requires_external_order_deduplication": True}
    else:  # inventory-aware market-making quote proposal
        half_spread = _positive(p, "half_spread_bps", 10) / 10000
        if half_spread >= 1:
            raise ValueError("half_spread_bps must be below 10000")
        target = _nonnegative(p, "target_inventory", inventory)
        skew = _nonnegative(p, "skew_bps_per_unit", 0) / 10000
        center = price * (1 - (inventory - target) * skew)
        bid, ask = center * (1 - half_spread), center * (1 + half_spread)
        if bid <= 0 or not math.isfinite(ask):
            raise ValueError("inventory skew produced an invalid quote")
        metadata = {"inventory": inventory, "target_inventory": target,
                    "requires_live_orderbook_and_cancel_replace": True,
                    "warning": "bar-based quotes do not simulate queue position or adverse selection"}
    result = []
    if bid is not None and cash >= bid * quantity:
        result.append(proposal("buy", "funded passive bid proposal", quantity=quantity,
                                order_type="limit", limit_price=bid, metadata=metadata.copy()))
    if ask is not None and inventory >= quantity:
        result.append(proposal("sell", "inventory-backed passive ask proposal", quantity=quantity,
                                order_type="limit", limit_price=ask, metadata=metadata.copy()))
    return result
