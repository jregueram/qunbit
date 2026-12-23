"""Read native executable books without invoking the legacy CHF conversion path."""
from paper_trading.native_currency import NativeQuote, NativeInputError, freshness
from paper_trading.native_quote_route import Leg, route

VENUES=frozenset(("kraken","gate","mexc"))

def native_book(row, *, fetch, clock, wait=None):
    if not isinstance(row,dict):raise NativeInputError("missing_catalog")
    venue=row.get("venue");symbol=row.get("market_id");key=row.get("market_key")
    if venue not in VENUES or not isinstance(symbol,str) or not symbol or key!=venue+":"+symbol:
        raise NativeInputError("invalid_market_identity")
    if row.get("quote") not in ("USD","USDT") or not row.get("base") or row["base"]==row["quote"]:
        raise NativeInputError("unsupported_route")
    if row.get("manual_available") is not True:raise NativeInputError("market_not_executable")
    book=fetch(venue,symbol)
    observed=clock()
    # Do not rewrite timestamps or accept future data. The opt-in wait is
    # strictly bounded, and the original 60-second limit is checked again.
    if wait is not None and freshness(book,observed)=="future_timestamp":
        delay=max(book.bid_at,book.ask_at,book.received_at)-observed
        if 0<delay<=2 and book.current(observed+delay):
            wait(delay)
    return NativeQuote(venue,key,row["base"],row["quote"],book).validate(clock())

def funded_route(native, settlement, now, fx=None):
    """Explicit same-venue conversion only; never infer or move balances."""
    native.validate(now)
    if fx is not None and native.currency!=settlement:
        fx.validate(now)
        if fx.venue!=native.venue:raise NativeInputError("cross_venue_funding")
    return route(Leg(native.market,native.base,native.currency,native.book),settlement,now,
                 Leg(fx.market,fx.base,fx.currency,fx.book) if fx else None)
