"""Compatibility for the standalone frozen-inventory observer."""

from paper_trading.valuation_kraken import (
    BATCH_LIMIT,
    CATALOG,
    URL,
    KrakenSnapshots,
    aliases,
    confirmed,
)

__all__ = ["BATCH_LIMIT", "CATALOG", "URL", "KrakenSnapshots", "aliases", "confirmed"]
