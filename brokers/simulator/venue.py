"""Single CHF cash instrument; all quotes, fees and fills are illustrative."""

from dataclasses import dataclass
from datetime import datetime, timezone

SYMBOL = "SIM-CHF"
BROKER = "LOCAL-PAPER"


@dataclass(frozen=True)
class Quote:
    bid_cents: int
    ask_cents: int
    at: datetime
    depth: int = 20

    def __post_init__(self):
        if any(
            type(x) is not int for x in (self.bid_cents, self.ask_cents, self.depth)
        ):
            raise ValueError("quote requires integer cents and units")
        if not (
            0 < self.bid_cents <= self.ask_cents <= 10**8 and 0 <= self.depth <= 10**6
        ):
            raise ValueError("invalid simulated book")
        if not isinstance(self.at, datetime) or self.at.utcoffset() is None:
            raise ValueError("timestamp must include timezone")

    @property
    def mid(self):
        return (self.bid_cents + self.ask_cents) // 2

    def record(self):
        return {
            "bid_cents": self.bid_cents,
            "ask_cents": self.ask_cents,
            "at": self.at.astimezone(timezone.utc).isoformat(),
            "depth": self.depth,
        }


def execution(side, quantity, quote):
    """Marketable IOC, one cent slippage/unit. Commission 5 bps, min CHF 0.05."""
    units = min(quantity, quote.depth)
    if not units:
        return None
    touch = quote.ask_cents if side == "buy" else quote.bid_cents
    price = touch + 1 if side == "buy" else max(1, touch - 1)
    value = units * price
    fee = max(5, (value * 5 + 9999) // 10000)
    return {
        "quantity": units,
        "price_cents": price,
        "commission_cents": fee,
        "spread_cost_cents": units * abs(touch - quote.mid),
        "slippage_cents": units * abs(price - touch),
        "financing_cents": 0,
    }
