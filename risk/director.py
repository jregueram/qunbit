"""Independent deterministic veto for the isolated CHF cash account."""

from dataclasses import dataclass
from datetime import datetime
from brokers.simulator.venue import Quote


@dataclass(frozen=True)
class Limits:
    max_data_age_seconds: int = 30
    max_position_pct: int = 25
    max_order_pct: int = 20
    max_drawdown_pct: int = 10
    max_daily_loss_pct: int = 5


def veto(
    *,
    limits: Limits,
    quote: Quote,
    now: datetime,
    side,
    quantity,
    fill,
    cash,
    held,
    peak,
    day_open,
    halted,
    reconciled,
    online,
):
    if halted:
        return "emergency_stop"
    if not online:
        return "broker_offline"
    if not reconciled:
        return "reconciliation_required"
    age = (now - quote.at).total_seconds()
    if age < 0 or age > limits.max_data_age_seconds:
        return "future_or_stale_quote"
    if not fill:
        return "no_liquidity"
    if side == "sell":
        if quantity > held:
            return "shorting_disabled"
        if cash + fill["quantity"] * fill["price_cents"] < fill["commission_cents"]:
            return "insufficient_cash"
        return None  # Allow an orderly reduction under loss limits.
    equity = cash + held * quote.mid
    executed = fill["quantity"]
    projected_equity = (
        equity + executed * (quote.mid - fill["price_cents"]) - fill["commission_cents"]
    )
    if min(equity, projected_equity) * 100 <= peak * (100 - limits.max_drawdown_pct):
        return "drawdown_limit"
    if min(equity, projected_equity) * 100 <= day_open * (
        100 - limits.max_daily_loss_pct
    ):
        return "daily_loss_limit"
    cost = fill["price_cents"] * quantity + fill["commission_cents"]
    if cost > cash:
        return "insufficient_cash"
    if cost * 100 > equity * limits.max_order_pct:
        return "order_size_limit"
    if (held + quantity) * quote.mid * 100 > projected_equity * limits.max_position_pct:
        return "concentration_limit"
    return None
