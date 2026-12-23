from threading import Lock
from types import SimpleNamespace

import pytest
from paper_trading.universe40 import fresh_peer


NOW = 1_800_000_015
BAR = 1_800_000_000
PAIR = ("kraken", "USD")


def product(base, **kw):
    return dict(dict(market_key="kraken:"+base+"USD", base=base, venue="kraken", quote="USD",
                     status="below_cost", manual_available=True, bid=1, ask=1.001,
                     spread_bps=10, quote_volume_24h=100000, comparison_s=30,
                     source_at=NOW-20, received_at=NOW-19, expires_at=NOW+70), **kw)


def select(*rows, **kw):
    catalog = SimpleNamespace(lock=Lock(), by_key={r["market_key"]:r for r in rows})
    replaced = product("OLD")
    options = dict(funded={PAIR}, skip=set(), last={}, cooldown={}, cash_short=lambda r:False)
    options.update(kw)
    return fresh_peer(catalog, NOW, replaced, **options)


def test_fresh_peer_priority_and_copy():
    old, other = product("OLD"), product("ALT")
    buy = product("BUY", status="candidate", research_signal="buy")
    assert select(old, other, buy)["market_key"] == buy["market_key"]
    picked = select(old, other)
    assert picked["market_key"] == other["market_key"] and picked["research_only_screen"]
    assert "research_only_screen" not in other
    assert picked["received_at"] == other["received_at"]
    assert select(other, buy, last={buy["market_key"]:BAR})["base"] == "ALT"
    assert select(old) is None


def test_fresh_peer_bounded_eligibility():
    one, two = product("ONE"), product("TWO", spread_bps=5)
    key = two["market_key"]
    assert select(one, two)["market_key"] == key
    for blocked in (dict(last={key:NOW}), dict(skip={key}), dict(cooldown={key:NOW+1}),
                    dict(cash_short=lambda r:r["base"]=="TWO")):
        assert select(one, two, **blocked)["market_key"] == one["market_key"]
    assert select(two, cooldown={key:NOW})["market_key"] == key
    assert select(two, funded=set()) is None
    assert select(two, last={key:BAR-1}) is not None
    assert select(one, two, last={key:BAR-1, one["market_key"]:BAR-2})["base"] == "ONE"
    assert select(two, cash_short=lambda _:1/0) is None


@pytest.mark.parametrize("change", [
    {"manual_available":False}, {"status":"low_volume"}, {"status":"stale"},
    {"status":"closed"}, {"source_at":NOW+1}, {"received_at":NOW+1},
    {"expires_at":NOW}, {"source_at":NOW-90}, {"received_at":NOW-90},
    {"quote":"EUR"}, {"quote":"USDT"}, {"venue":"mexc"}, {"venue":"gate"},
    {"market_key":"kraken:USDTZUSD"}, {"market_key":"kraken:ZEURZUSD"},
    {"quote_volume_24h":49999}, {"quote_volume_24h":float("nan")}, {"bid":1.1},
    {"ask":0}, {"spread_bps":75.01}, {"comparison_s":None}, {"comparison_s":91},
])
def test_fresh_peer_invalid_inputs(change):
    assert select(product("X", **change)) is None


def test_fresh_peer_funded_usdt_and_mismatched_catalog():
    row = product("X", market_key="gate:X_USDT", venue="gate", quote="USDT")
    replaced = product("Y", market_key="gate:Y_USDT", venue="gate", quote="USDT")
    catalog = SimpleNamespace(lock=Lock(), by_key={"gate:OTHER":row})
    def call():
        return fresh_peer(catalog, NOW, replaced, {("gate","USDT")}, {}, {}, {}, lambda r:False)
    assert call() is None
    catalog.by_key = {row["market_key"]:row}
    assert call()["market_key"] == row["market_key"]
    assert fresh_peer(object(), NOW, replaced, {PAIR}, {}, {}, {}, lambda r:False) is None
