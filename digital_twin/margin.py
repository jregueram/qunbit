"""Isolated linear-derivative stress scenario. Prices, rates and collateral are illustrative CHF cents."""

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
import json


@dataclass(frozen=True)
class Tick:
    second: int
    bid: int
    ask: int
    depth: int

    def __post_init__(self):
        if any(
            type(n) is not int or n < 0
            for n in (self.second, self.bid, self.ask, self.depth)
        ):
            raise ValueError("invalid tick")
        if not 0 < self.bid <= self.ask:
            raise ValueError("invalid spread")

    @property
    def mid(self):
        return (Decimal(self.bid) + self.ask) / 2


def _ceil(value):
    return int(Decimal(value).to_integral_value(rounding=ROUND_CEILING))


def microcapital(
    *, cash_cents, notional_cents, roundtrip_fixed_cents, roundtrip_bps, target_bps
):
    values = (
        cash_cents,
        notional_cents,
        roundtrip_fixed_cents,
        roundtrip_bps,
        target_bps,
    )
    if (
        any(type(v) is not int or v < 0 for v in values)
        or min(cash_cents, notional_cents) == 0
    ):
        raise ValueError("positive capital and size required")
    fees = roundtrip_fixed_cents + _ceil(
        Decimal(notional_cents) * roundtrip_bps / 10000
    )
    gross = Decimal(notional_cents) * target_bps / 10000
    return {
        "source": "illustrative",
        "cash_only": True,
        "cost_cents": fees,
        "break_even_bps": _ceil(Decimal(10000) * fees / notional_cents),
        "covers_costs": gross > fees,
        "funded_with_cost_reserve": notional_cents + fees <= cash_cents,
    }


def margin_path(
    ticks,
    *,
    collateral,
    contracts,
    multiplier=1,
    initial_bps=2000,
    maintenance_bps=1000,
    daily_funding_bps=1,
    commission=2,
    slippage=1,
):
    """Signed contracts. Maintenance breach latches liquidation until full size can trade."""
    whole = (
        collateral,
        multiplier,
        initial_bps,
        maintenance_bps,
        daily_funding_bps,
        commission,
        slippage,
    )
    if (
        any(type(v) is not int or v < 0 for v in whole)
        or min(collateral, multiplier) < 1
    ):
        raise ValueError("invalid model assumptions")
    if (
        type(contracts) is not int
        or not contracts
        or not 0 < maintenance_bps <= initial_bps <= 10000
    ):
        raise ValueError("invalid contract count or margins")
    if not ticks or any(b.second <= a.second for a, b in zip(ticks, ticks[1:])):
        raise ValueError("ticks must have increasing timestamps")
    units = contracts * multiplier
    first = ticks[0]
    entry = first.ask + slippage if units > 0 else max(1, first.bid - slippage)
    available = collateral - commission + units * (first.mid - entry)
    initial = _ceil(abs(units) * first.mid * initial_bps / 10000)
    result = {
        "source": "illustrative",
        "currency": "CHF",
        "units": "cents",
        "initial_required": initial,
        "collateral": collateral,
        "status": "rejected",
        "marks": [],
    }
    if first.depth < abs(contracts) or available < initial:
        result["reason"] = (
            "entry_depth" if first.depth < abs(contracts) else "initial_margin"
        )
        return result
    result.update(entry_price=entry, status="open")
    funding = Decimal(0)
    prev = first
    force_close = False
    for tick in ticks:
        elapsed = tick.second - prev.second
        funding += abs(units) * prev.mid * daily_funding_bps * elapsed / (86400 * 10000)
        fees = commission + _ceil(funding)
        equity = collateral + units * (tick.mid - entry) - fees
        maintenance = _ceil(abs(units) * tick.mid * maintenance_bps / 10000)
        force_close |= equity <= maintenance
        mark = {
            "second": tick.second,
            "equity_cents": float(equity),
            "maintenance_cents": maintenance,
            "funding_cents": _ceil(funding),
            "liquidation_required": force_close,
        }
        result["marks"].append(mark)
        if force_close:
            result["status"] = "liquidation_pending"
            if tick.depth >= abs(contracts):
                exit_price = (
                    max(1, tick.bid - slippage) if units > 0 else tick.ask + slippage
                )
                cash = collateral + units * (exit_price - entry) - fees - commission
                result.update(
                    status="liquidated",
                    exit_price=exit_price,
                    cash_cents=cash,
                    deficit_cents=max(0, -cash),
                    net_pnl_cents=cash - collateral,
                )
                break
        prev = tick
    return result


def demo():
    return {
        "margin": margin_path(
            [
                Tick(0, 999, 1001, 50),
                Tick(86400, 751, 753, 0),
                Tick(86401, 700, 704, 50),
            ],
            collateral=9500,
            contracts=40,
        ),
        "microcapital": microcapital(
            cash_cents=9500,
            notional_cents=2500,
            roundtrip_fixed_cents=50,
            roundtrip_bps=8,
            target_bps=100,
        ),
    }


if __name__ == "__main__":
    print(json.dumps(demo(), indent=2))
