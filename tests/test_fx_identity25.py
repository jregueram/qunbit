"""Public book identity and freshness checks. No real requests or settlement."""
from decimal import Decimal as D

import pytest

from paper_trading.native_currency import NativeInputError, NativeQuote
from paper_trading.native_l2_depth88 import fetch_l2
from paper_trading.usd139 import convert


NOW = 1797903519
PAIR = "USDTZUSD"
ROW = dict(venue="kraken", market_id=PAIR, market_key="kraken:"+PAIR,
           base="USDT", quote="USD", manual_available=True,
           wsname="USDT/USD", altname="USDTUSD")


def levels(stamp=NOW-1):
    return dict(bids=[["0.99874", "8361", stamp]],
                asks=[["0.99875", "111083", stamp]])


def fetch(result):
    def public(url, params):
        assert url == "https://api.kraken.com/0/public/Depth"
        assert params == {"pair": PAIR, "count": 20}
        return {"error": [], "result": result}

    return fetch_l2(ROW, fetch=public, clock=lambda: NOW)


def test_fx25_accept_canonical_pair_and_keep_source_times():
    book = fetch({PAIR: levels()})
    assert (book.venue, book.market, book.base, book.currency) == (
        "kraken", "kraken:USDTZUSD", "USDT", "USD")
    top = book.top(NOW)
    assert (top.bid, top.ask) == (D("0.99874"), D("0.99875"))
    assert top.bid_at == top.ask_at == NOW-1
    assert top.received_at == NOW


@pytest.mark.parametrize("symbol", ["XXBTZUSD", "USDCUSD", "USDTUSD", "USDT/USD", "usdtzusd", ""])
def test_fx25_wrong_pair_never_inherits_requested_identity(symbol):
    # Even a plausible rate with a single valid, fresh level is not this instrument.
    with pytest.raises(NativeInputError, match="provider_depth_invalid"):
        fetch({symbol: levels()})


@pytest.mark.parametrize("result", [{}, {PAIR: levels(), "USDCUSD": levels()}])
def test_fx25_missing_or_ambiguous_book_rejected(result):
    with pytest.raises(NativeInputError, match="provider_depth_missing"):
        fetch(result)


def test_fx25_unchanged_settlement_age_cutoff():
    book = fetch({PAIR: levels(NOW-30)})
    leg = NativeQuote(book.venue, book.market, book.base, book.currency, book.top(NOW))
    with pytest.raises(NativeInputError, match="native_depth_consumed_or_insufficient_l2"):
        convert("USDT", D("10"), leg, NOW)


@pytest.mark.parametrize("stamp,reason", [(NOW-61, "native_stale"), (NOW+1, "future_timestamp")])
def test_fx25_canonical_pair_still_requires_fresh_levels(stamp, reason):
    with pytest.raises(NativeInputError, match=reason):
        fetch({PAIR: levels(stamp)})
