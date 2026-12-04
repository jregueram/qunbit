"""Entrada de symbol_info_tick de un terminal demo, provista por el llamante."""

from datetime import datetime, timezone
from brokers.marketdata import tick


def from_tick(symbol, quote, *, trade_mode):
    if trade_mode != 0:
        raise ValueError("Solo cuenta MT5 demo")
    return tick(
        "MT5 demo",
        symbol,
        datetime.fromtimestamp(quote.time_msc / 1000, timezone.utc).isoformat(),
        quote.bid,
        quote.ask,
    )
