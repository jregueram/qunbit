"""Synthetic fixtures only. No database, engine, live transport or order gateway."""
from copy import deepcopy
from decimal import Decimal as D

import pytest

from learning import paired15, reserve31 as r


BAR = 36000
NOW = BAR + 12
RISING = [8.78 + n / 10 for n in range(12)] + [9.98]


def quote(at, **changes):
    q = dict(bid="9.99", ask="10", bid_size="1.94", ask_size="1.94",
             bid_at=at-1, ask_at=at-1, received_at=at)
    return dict(q, **changes)


def record(bar=BAR, tail=RISING, **changes):
    prices = [9.0] * (40-len(tail)) + tail
    bars = [[t, price, t+1] for t, price in zip(range(bar-39*300, bar+1, 300), prices)]
    e = dict(version=paired15.VERSION, market="gate:ALPHA_USDT", base="ALPHA",
             currency="USDT", bar=bar, closed_bars=bars, at=bar+10, frozen_at=bar+11,
             step="0.001", min_quantity="0.001", min_notional="1", fee_fraction="0.001",
             minimum_fee="0.05", slippage="0.0005", initial_guard=True, hurdle=0.014,
             quote=quote(bar+10), quantity="0.9", spent="9.06", votes=[True, False, None])
    return dict(e, **changes)


def observed(e, rules=None, **changes):
    at = e["at"] + 902
    q = quote(at, bid="11", ask="11.01")
    q.update(changes)
    terms = {k: e[k] for k in ("step", "min_quantity", "min_notional")}
    terms.update(rules or {})
    result = paired15.payoff(e, q, terms, at, "scheduled_l2")
    return dict(result, parent=paired15.pack(e)[1])


def execution():
    plan = r.signal(record(), NOW)
    e = record(BAR+300)
    return e, r.enter(plan, e)


def test_signal_recovers_from_two_higher_closes_and_ignores_outcomes():
    e = record(tail=[11.0]*10 + [9.0, 9.2, 9.98])
    s = r.signal(e, NOW)
    assert s["targets"] == {"hour": 11.0}
    assert s == r.signal(dict(e, outcome={"pnl": 1000}, votes=[False]*3), NOW)
    assert r.signal(record(tail=[11.0]*10 + [9.0, 9.98, 9.2]), NOW)["targets"] == {}


def test_distributed_rise_and_momentum_have_distinct_lookbacks():
    s = r.signal(record(), NOW)
    assert s["targets"] == pytest.approx({"distributed": 9.98**2/8.78, "momentum": 9.98**2/9.48})
    jump = [9.0]*12 + [9.98]
    assert set(r.signal(record(tail=jump), NOW)["targets"]) == {"momentum"}
    assert r.signal(record(tail=[9.9]*12+[9.98]), NOW)["targets"] == {}


@pytest.mark.parametrize("bad", [
    {"initial_guard": False}, {"hurdle": 0}, {"hurdle": .04}, {"hurdle": float("nan")},
    {"frozen_at": NOW+1}, {"frozen_at": BAR+9}, {"minimum_fee": ".04"},
    {"version": "other"}, {"currency": "USD"}, {"market": "mexc:BETAUSDT"},
    {"quote": quote(BAR+11)}, {"quote": quote(BAR+10, bid_at=BAR-20)},
])
def test_signal_rejects_invalid_terms_timing_or_guard(bad):
    with pytest.raises(ValueError):
        r.signal(record(**bad), NOW)


def test_history_seen_after_snapshot_is_future_even_if_known_now():
    e = record()
    e["closed_bars"][-1][2] = BAR+11
    with pytest.raises(ValueError, match="timing"):
        r.signal(e, NOW)
    with pytest.raises(ValueError, match="timing"):
        r.signal(record(), BAR+51)
    with pytest.raises(ValueError, match="history"):
        r.signal(record(closed_bars=record()["closed_bars"][1:]), NOW)


@pytest.mark.parametrize("market", ["gate:ALPHA_USDT", "mexc:ALPHAUSDT"])
def test_next_bar_exact_depth_costs_and_repriced_exit(market):
    plan = r.signal(record(market=market), NOW)
    e = record(BAR+300, market=market)
    original = deepcopy((plan, e))
    fills = r.enter(plan, e)
    evidence = observed(e)
    assert set(fills) == {"normal", "stress"}
    for mode, paid, net in (("normal", "9.76", "0.85"), ("stress", "9.81", "0.74")):
        fill = fills[mode]
        assert fill["arms"] == ["distributed", "momentum"]
        assert D(fill["qty"]) == D(".97")
        assert D(fill["paid"]) == D(paid)
        assert fill["at"] == e["at"]
        assert D(r.exit_net(fill, e, evidence, mode)) == D(net)
    assert (plan, e) == original


@pytest.mark.parametrize("bad,why", [
    ({"bar": BAR}, "expiry"), ({"bar": BAR+600}, "expiry"),
    ({"at": NOW+301, "frozen_at": NOW+301}, "expiry"),
    ({"frozen_at": BAR+321}, "expiry"), ({"market": "mexc:ALPHAUSDT"}, "expiry"),
    ({"step": ".01"}, "terms"), ({"minimum_fee": ".06"}, "terms"),
    ({"quote": quote(BAR+311)}, "unpriced"),
    ({"quote": quote(BAR+310, bid_at=BAR+299)}, "cross_bar"),
    ({"quote": quote(BAR+310, bid="9.98", ask="9.99")}, "confirmation"),
    ({"quote": quote(BAR+310, bid="9.99", ask="10.02")}, "liquidity"),
    ({"quote": quote(BAR+310, bid_size="1.939")}, "liquidity"),
    ({"quote": quote(BAR+310, ask_size="1.939")}, "liquidity"),
])
def test_entry_rejects_bad_book_or_changed_terms(bad, why):
    e = dict(record(BAR+300), **bad)
    with pytest.raises(ValueError, match=why):
        r.enter(r.signal(record(), NOW), e)


@pytest.mark.parametrize("terms", [{"minimum_fee": ".16"}, {"min_notional": "10"}, {"min_quantity": "1"}])
def test_no_fill_if_initial_loss_or_lot_limits_exceeded(terms):
    assert r.enter(r.signal(record(**terms), NOW), record(BAR+300, **terms)) == {}


def test_separate_cost_reserve_for_each_scenario():
    plan = r.signal(record(), NOW)
    e = record(BAR+300)
    plan["targets"] = {"momentum": 10.20, "distributed": 10.10}
    fills = r.enter(plan, e)
    assert set(fills) == {"normal"}
    assert fills["normal"]["arms"] == ["momentum"]


@pytest.mark.parametrize("fault,why", [
    ("parent", "binding"), ("fill_time", "binding"), ("entry", "binding"),
    ("pnl", "replay"), ("proceeds", "replay"), ("lot", "lot_change"),
    ("late", "outside_window"), ("early", "outside_window"), ("depth", "depth"),
])
def test_exit_requires_original_terms_window_and_complete_replay(fault, why):
    e, fills = execution()
    fill = fills["normal"]
    rules = {"step": ".01"} if fault == "lot" else {}
    result = observed(e, rules=rules, bid_size=".95" if fault == "depth" else "1.94")
    if fault == "parent":
        result["parent"] = "0"*64
    elif fault == "fill_time":
        fill["at"] -= 1
    elif fault == "entry":
        e["minimum_fee"] = ".06"
    elif fault == "pnl":
        result["pnl"][0] += 1
    elif fault == "proceeds":
        result["proceeds"] = "1000"
    elif fault == "late":
        result["at"] = e["at"]+901+paired15.MAX_LAG
    elif fault == "early":
        result["quote"]["bid_at"] = e["at"]+899
    with pytest.raises(ValueError, match=why):
        r.exit_net(fill, e, result, "normal")
