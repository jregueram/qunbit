"""Versioned boundary contracts. All timestamps must be timezone aware UTC.

Prices, cash and quantities are floats for research. This is not a settlement ledger.
Instrument support denotes metadata and simulation, never a verified broker connection.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import StrEnum
import math
from typing import Any


def utc(value: str | datetime) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    if not isinstance(result, datetime) or result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("A timezone-aware timestamp is required")
    return result.astimezone(timezone.utc)


def timestamp(value: str | datetime) -> str:
    return utc(value).isoformat(timespec="microseconds")


def finite_positive(name: str, value: float, allow_zero: bool = False) -> None:
    if not math.isfinite(value) or (value < 0 if allow_zero else value <= 0):
        raise ValueError(f"{name} must be finite and {'nonnegative' if allow_zero else 'positive'}")


class AssetClass(StrEnum):
    EQUITY = "equity"
    ETF = "etf"
    BOND = "bond"
    INDEX = "index"
    FOREX = "forex"
    CRYPTO = "crypto"
    COMMODITY = "commodity"
    FUTURE = "future"
    OPTION = "option"
    CFD = "cfd"


@dataclass(frozen=True)
class Instrument:
    symbol: str
    asset_class: AssetClass = AssetClass.EQUITY
    currency: str = "EUR"
    tick_size: float = 0.01
    quantity_step: float = 0.000001
    min_quantity: float = 0.000001
    multiplier: float = 1.0
    expiry: str | None = None
    venue: str = "PAPER"

    def __post_init__(self):
        if not self.symbol or not self.currency or len(self.currency) != 3:
            raise ValueError("symbol and ISO-style three-letter currency required")
        AssetClass(self.asset_class)
        for name in ("tick_size", "quantity_step", "min_quantity", "multiplier"):
            finite_positive(name, getattr(self, name))
        if self.expiry:
            object.__setattr__(self, "expiry", timestamp(self.expiry))

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Quote:
    symbol: str
    at: str
    bid: float
    ask: float
    bid_size: float
    ask_size: float
    source: str = "synthetic"
    available_at: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "at", timestamp(self.at))
        for name in ("bid", "ask"):
            finite_positive(name, getattr(self, name))
        for name in ("bid_size", "ask_size"):
            finite_positive(name, getattr(self, name), allow_zero=True)
        if not self.symbol or self.ask < self.bid or not self.source:
            raise ValueError("Invalid quote symbol, spread, or source")
        if self.available_at and utc(self.available_at) < utc(self.at):
            raise ValueError("Quote cannot be available before its event time")
        object.__setattr__(self, "available_at", timestamp(self.available_at or self.at))

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    def to_dict(self) -> dict:
        d = asdict(self)
        d["at"] = timestamp(self.at)
        d["available_at"] = timestamp(self.available_at or self.at)
        return d


@dataclass(frozen=True)
class Order:
    client_order_id: str
    symbol: str
    side: str
    quantity: float
    created_at: str
    kind: str = "market"
    limit_price: float | None = None
    stop_price: float | None = None
    trailing_distance: float | None = None
    expires_at: str | None = None
    strategy: str = "manual"

    def __post_init__(self):
        if not self.client_order_id or not self.symbol or self.side not in ("buy", "sell"):
            raise ValueError("Order requires id, symbol and buy/sell side")
        finite_positive("quantity", self.quantity)
        object.__setattr__(self, "created_at", timestamp(self.created_at))
        if self.kind not in ("market", "limit", "stop", "stop_limit", "trailing_stop"):
            raise ValueError("Unsupported order kind")
        for name in ("limit_price", "stop_price", "trailing_distance"):
            if getattr(self, name) is not None:
                finite_positive(name, getattr(self, name))
        if self.kind in ("limit", "stop_limit") and self.limit_price is None:
            raise ValueError("limit_price required")
        if self.kind in ("stop", "stop_limit") and self.stop_price is None:
            raise ValueError("stop_price required")
        if self.kind == "trailing_stop" and self.trailing_distance is None:
            raise ValueError("trailing_distance required")
        if self.expires_at and utc(self.expires_at) <= utc(self.created_at):
            raise ValueError("Order expiry must follow creation")
        if self.expires_at:
            object.__setattr__(self, "expires_at", timestamp(self.expires_at))

    def to_dict(self) -> dict:
        d = asdict(self)
        d["created_at"] = timestamp(self.created_at)
        if self.expires_at:
            d["expires_at"] = timestamp(self.expires_at)
        return d


@dataclass(frozen=True)
class PaperRiskLimits:
    """Paper execution constraints; ``None`` disables optional strategic caps.

    Ordinary construction retains the historical demonstration profile. Use
    ``make_algorithm_broker`` for allocation decided by the algorithm with only
    long/cash solvency, available liquidity, data validity and owner controls.
    """
    max_gross_exposure: float = 1.0
    max_symbol_weight: float | None = 0.5
    max_drawdown: float | None = 0.20
    max_daily_loss: float | None = 0.05
    max_spread_bps: float | None = 100.0
    max_quote_age_seconds: float = 300.0
    max_participation: float = 0.10
    max_order_notional: float | None = 10000.0
    allow_short: bool = False
    max_leverage: float = 1.0

    def __post_init__(self):
        if not isinstance(self.allow_short, bool):
            raise ValueError("allow_short must be a boolean")
        for name in ("max_gross_exposure", "max_quote_age_seconds", "max_participation", "max_leverage"):
            finite_positive(name, getattr(self, name))
        for name in ("max_symbol_weight", "max_drawdown", "max_daily_loss", "max_spread_bps", "max_order_notional"):
            if getattr(self, name) is not None:
                finite_positive(name, getattr(self, name))
        for name in ("max_drawdown", "max_daily_loss", "max_participation", "max_symbol_weight"):
            if getattr(self, name) is not None and getattr(self, name) > 1:
                raise ValueError(f"{name} must be <= 1")


@dataclass(frozen=True)
class CostModel:
    commission_bps: float = 2.0
    minimum_commission: float = 0.0
    slippage_bps: float = 1.0
    financing_rate: float = 0.0
    borrow_rate: float = 0.0

    def __post_init__(self):
        for name, value in asdict(self).items():
            finite_positive(name, value, allow_zero=True)
        if self.slippage_bps >= 10000:
            raise ValueError("Slippage must remain below 100% to keep sell prices positive")


@dataclass(frozen=True)
class SignalEnvelope:
    symbol: str
    at: str
    action: str
    confidence: float
    model_version: str
    evidence: tuple[str, ...] = ()
    schema: str = "qunbit-extension/v1"

    def __post_init__(self):
        utc(self.at)
        if self.action not in ("buy", "sell", "hold", "abstain"):
            raise ValueError("Invalid signal action")
        if not math.isfinite(self.confidence) or not 0 <= self.confidence <= 1:
            raise ValueError("confidence must be in [0,1]")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

