"""Isolated USD/USDT routing prototype. No network, order or ledger mutation."""
from dataclasses import dataclass
from decimal import Decimal as D
from math import isfinite
from paper_trading.v2_market import Book
from paper_trading.market_orders import converted

SUPPORTED = frozenset(("USD", "USDT"))

class UnusableQuote(ValueError):
    def __init__(self, leg, reason):
        self.leg, self.reason = leg, reason
        super().__init__(f"{leg}:{reason}")

def check_book(book, now, leg):
    if not isfinite(now) or now < 0:
        raise ValueError("invalid_clock")
    if not isinstance(book, Book) or book.received_at is None:
        raise UnusableQuote(leg, "missing_observed_depth")
    stamps = (book.bid_at, book.ask_at, book.received_at)
    if max(stamps) > now:
        raise UnusableQuote(leg, "future_timestamp")
    if not book.current(now):
        raise UnusableQuote(leg, "stale")
    return book

@dataclass(frozen=True)
class Leg:
    market: str
    base: str
    quote: str
    book: Book

@dataclass(frozen=True)
class Route:
    native: Leg
    settlement: str
    book: Book
    fx: Leg | None
    legs: int

def inverse(book):
    # USD/USDT from a USDT/USD book. Quantities are in the new base USD.
    return Book(D(1)/book.ask, D(1)/book.bid,
                book.ask_size*book.ask, book.bid_size*book.bid,
                book.ask_at, book.bid_at, book.received_at)

def route(native, settlement, now, fx=None):
    if not isinstance(native, Leg) or native.quote not in SUPPORTED:
        raise ValueError("unsupported_native_currency")
    if settlement not in SUPPORTED:
        raise ValueError("unsupported_settlement")
    if native.base == native.quote or not native.market:
        raise ValueError("invalid_market_identity")
    book = check_book(native.book, now, "native")
    if native.quote == settlement:
        # A native-funded transaction has one leg, even when FX is unavailable.
        return Route(native, settlement, book, None, 1)
    if not isinstance(fx, Leg) or (fx.base, fx.quote) != ("USDT", "USD") or not fx.market:
        raise UnusableQuote("fx", "missing_usdt_usd_book")
    cross = check_book(fx.book, now, "fx")
    if native.quote == "USD":
        cross = inverse(cross)
    result = converted(book, cross)
    check_book(result, now, "combined")
    return Route(native, settlement, result, fx, 2)

def usd_value(quantity, currency, now, fx=None):
    """Indicative USD marking of cash, not an execution or a cash transfer."""
    q = D(str(quantity))
    if not q.is_finite() or q < 0:
        raise ValueError("invalid_cash_quantity")
    if currency == "USD":
        return q
    if currency != "USDT":
        raise ValueError("unsupported_currency")
    if q == 0:
        return D(0)
    if not isinstance(fx, Leg) or (fx.base, fx.quote) != ("USDT", "USD"):
        raise UnusableQuote("valuation_fx", "missing_usdt_usd_book")
    return q * check_book(fx.book, now, "valuation_fx").mid

def wallet_usd(balances, now, fx=None):
    """Fail closed on an incomplete valuation; do not assume a stablecoin peg."""
    if set(balances) - SUPPORTED:
        raise ValueError("unsupported_wallet_currency")
    return sum((usd_value(q, c, now, fx) for c, q in balances.items()), D(0))
