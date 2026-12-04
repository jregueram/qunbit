"""Fixed-notional smoke test on indicative ECB quotes; no live strategy entry point."""

import json
from collections import deque
from datetime import datetime, timezone
from decimal import Decimal
from importlib.metadata import version

from learning.lab import snapshot


START = Decimal("10000")
HALF_SPREAD = Decimal("0.0001")
FEE = Decimal("0.25")
SIZE = 1000
LOOKBACK = 20


class Trend:
    def __init__(self):
        self.window = deque(maxlen=LOOKBACK + 1)
        self.long = False

    def target_change(self, mid, terminal=False):
        long = (
            not terminal
            and len(self.window) == self.window.maxlen
            and self.window[-1] > self.window[0]
        )
        units = (int(long) - int(self.long)) * SIZE
        self.long = long
        self.window.append(mid)
        return units


def plan(rows):
    trend = Trend()
    return [
        trend.target_change(Decimal(str(mid)), i == len(rows) - 1)
        for i, (_, mid) in enumerate(rows)
    ]


def reference(rows):
    cash, fills = START, 0
    for (_, mid), units in zip(rows, plan(rows), strict=True):
        if units:
            execution = Decimal(str(mid)) + (HALF_SPREAD if units > 0 else -HALF_SPREAD)
            cash -= units * execution + FEE
            fills += 1
    return {
        "final_chf": float(cash),
        "fills": fills,
        "commission_chf": float(FEE * fills),
    }


def vectorbt_run(rows):
    import pandas as pd
    import vectorbt as vbt

    dates, values = zip(*rows)
    mid = pd.Series(values, index=pd.to_datetime(dates))
    orders = pd.Series(plan(rows), index=mid.index)
    signed_spread = orders.apply(
        lambda qty: float(HALF_SPREAD) * (1 if qty > 0 else -1 if qty < 0 else 0)
    )
    book = vbt.Portfolio.from_orders(
        mid,
        size=orders,
        price=mid + signed_spread,
        fixed_fees=float(FEE),
        init_cash=float(START),
        direction="longonly",
    )
    return {
        "final_chf": float(book.final_value()),
        "fills": int(book.orders.count()),
        "commission_chf": float(book.orders.fees.sum()),
    }


def nautilus_run(rows):
    from nautilus_trader.backtest.engine import BacktestEngine
    from nautilus_trader.backtest.models import FixedFeeModel
    from nautilus_trader.config import BacktestEngineConfig, LoggingConfig
    from nautilus_trader.model.currencies import CHF
    from nautilus_trader.model.data import QuoteTick
    from nautilus_trader.model.enums import AccountType, OmsType, OrderSide
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Money
    from nautilus_trader.test_kit.providers import TestInstrumentProvider
    from nautilus_trader.trading.strategy import Strategy

    venue = Venue("SIM")
    instrument = TestInstrumentProvider.default_fx_ccy("EUR/CHF", venue=venue)
    ticks = []
    for date, mid in rows:
        when = datetime.fromisoformat(date).replace(hour=23, tzinfo=timezone.utc)
        ts = int(when.timestamp()) * 1_000_000_000
        mid = Decimal(str(mid))
        ticks.append(
            QuoteTick(
                instrument.id,
                instrument.make_price(mid - HALF_SPREAD),
                instrument.make_price(mid + HALF_SPREAD),
                instrument.make_qty(SIZE),
                instrument.make_qty(SIZE),
                ts,
                ts,
            )
        )

    class TickTrend(Strategy):
        def __init__(self):
            super().__init__()
            self.rule = Trend()
            self.fills = 0
            self.fees = Decimal("0")

        def on_start(self):
            self.subscribe_quote_ticks(instrument.id)

        def on_quote_tick(self, tick):
            mid = (tick.ask_price.as_decimal() + tick.bid_price.as_decimal()) / 2
            qty = self.rule.target_change(mid, tick.ts_event == ticks[-1].ts_event)
            if qty:
                side = OrderSide.BUY if qty > 0 else OrderSide.SELL
                self.submit_order(
                    self.order_factory.market(
                        instrument.id, side, instrument.make_qty(abs(qty))
                    )
                )

        def on_order_filled(self, event):
            self.fills += 1
            self.fees += event.commission.as_decimal()

    engine = BacktestEngine(
        config=BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True))
    )
    try:
        engine.add_venue(
            venue=venue,
            oms_type=OmsType.NETTING,
            account_type=AccountType.CASH,
            starting_balances=[Money(float(START), CHF)],
            base_currency=None,
            fee_model=FixedFeeModel(Money(float(FEE), CHF)),
        )
        engine.add_instrument(instrument)
        engine.add_data(ticks)
        strategy = TickTrend()
        engine.add_strategy(strategy)
        engine.run()
        balance = engine.cache.account_for_venue(venue).balance_total(CHF)
        return {
            "final_chf": float(balance.as_decimal()),
            "fills": strategy.fills,
            "commission_chf": float(strategy.fees),
        }
    finally:
        engine.dispose()


def main():
    rows = snapshot()
    results = {
        name: fn(rows)
        for name, fn in [
            ("reference", reference),
            ("vectorbt", vectorbt_run),
            ("nautilus", nautilus_run),
        ]
    }
    print(
        json.dumps(
            {
                "versions": {p: version(p) for p in ("nautilus-trader", "vectorbt")},
                "data": "referencias históricas BCE; bid/ask y costes simulados",
                "results": results,
            },
            indent=2,
        )
    )
    for item in results.values():
        if any(
            abs(value - results["reference"][key]) > 1e-6 for key, value in item.items()
        ):
            raise RuntimeError("Diferencia entre motores de backtest")


if __name__ == "__main__":
    main()
