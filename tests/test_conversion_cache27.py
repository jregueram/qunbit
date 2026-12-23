"""Exercise the owner exit watcher under L2 cache pressure, offline."""
from dataclasses import replace
from unittest.mock import Mock

import pytest

from paper_trading import kraken_snapshot97 as snapshot, native_market_context as context
from paper_trading.native_currency import NativeInputError
from test_native_discovery import Catalog, NOW, owner, row
from test_native_fx_clock import fake_l2, routes


def cached_book(product, age, elapsed):
    book = fake_l2(product, age)
    return replace(book, received=NOW-elapsed,
                   bids=(replace(book.bids[0], at=NOW-elapsed),))


@pytest.mark.parametrize("already_cached", [True, False])
def test_watcher_keeps_current_conversion_at_capacity(tmp_path, monkeypatch, already_cached):
    market, cross = routes()
    cat = Catalog([market, cross])
    fx = cached_book(cross, 2, 2)
    # FX is the oldest observation but is still valid for both pulses.
    cache = cat._native_depth_cache = {cross["market_key"]: fx}
    if already_cached:
        cache[market["market_key"]] = fake_l2(market)
    for i in range(64-len(cache)):
        other = row(f"ALT{i}")
        cache[other["market_key"]] = cached_book(other, 1, 1 if i == 1 else 0)
    original = set(cache)
    calls = []

    def rest(r, *, clock):
        calls.append(r["market_key"])
        if r == cross:
            raise NativeInputError("native_stale")
        return fake_l2(r)

    ws = Mock(side_effect=NativeInputError("snapshot_rate_limit"))
    monkeypatch.setattr(context, "fetch_l2", rest)
    monkeypatch.setattr(snapshot, "fetch_snapshot", ws)
    position = (market["venue"], market["market_key"], market["base"], market["quote"])
    with owner(tmp_path, [position]) as authority:
        for _ in range(2):
            _, _, _, quote, depth = context.market_context(
                authority, cat, None, partial=True, watch_rows={}, fetch=rest)
            assert quote is not None and quote.book.ask_at == NOW-2
            assert position[:2] in depth
            assert cache[cross["market_key"]] is fx
            assert len(cache) == 64
    assert original-set(cache) == (set() if already_cached else {row("ALT1")["market_key"]})
    assert calls == [market["market_key"]]*2
    ws.assert_not_called()


@pytest.mark.parametrize("age,elapsed", [(23, 0), (30, 0), (1, 5)])
def test_retained_conversion_requires_refresh_and_fails_closed(tmp_path, monkeypatch, age, elapsed):
    market, cross = routes()
    cat = Catalog([market, cross])
    cat._native_depth_cache = {
        cross["market_key"]: cached_book(cross, age+elapsed, elapsed)}
    ws = Mock(side_effect=NativeInputError("snapshot_rate_limit"))

    def rest(r, *, clock):
        return fake_l2(r, 30 if r == cross else 0)

    monkeypatch.setattr(context, "fetch_l2", rest)
    monkeypatch.setattr(snapshot, "fetch_snapshot", ws)
    position = (market["venue"], market["market_key"], market["base"], market["quote"])
    with owner(tmp_path, [position]) as authority:
        _, _, marks, quote, depth = context.market_context(
            authority, cat, None, partial=True, watch_rows={}, fetch=rest)
    assert quote is None and position[:2] in marks and position[:2] not in depth
    ws.assert_called_once()
