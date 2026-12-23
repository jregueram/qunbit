"""Deterministic shadow matching with no live data or paper orders."""
from decimal import Decimal as D
import json
import pytest

from learning import maker22 as m, sleeve19 as s

T = 36000
K = s.BTC


def signals(name="trend", **changes):
    sig = dict(valid=True, buy=True, exit=False, score=.01, max_bars=10, reason="test")
    return {K: {name: dict(sig, **changes)}}


def books(t=T, **overrides):
    return {K: dict(dict(step=".001", minimum=".001", min_quote=".5",
                         bid="10", ask="10.01", bid_size="10", ask_size="10",
                         bid_at=t+1, ask_at=t+1, received=t+1), **overrides)}


def reserve(stress=False, **sig):
    w = m.new()
    event = m.tick(w, "trend", signals(**sig), {}, books(), T, T+1, stress)
    assert event["action"] == "reserve"
    p = w["pending"]
    assert not w["position"] and w["equity"] is None
    assert p["after"] == T+3 and p["until"] == T+38
    assert D(w["cash"]) + D(p["paid"]) == 100 and D(p["paid"]) <= 15
    assert D(p["limit"]) == 10
    return json.loads(s.encode(w))


def prints(*rows):
    return {K: dict(ok=True, rows=list(rows))}


def proof():
    return prints([T+9, "9.99", "1", "s", 2], [T+38, "9.991", "1", "s", 3])


@pytest.mark.parametrize("row", [
    [T+3, "9.90", "2", "s", 1],
    [T+38.001, "9.90", "2", "s", 1],
    [T+11, "10", "2", "s", 1],
    [T+9, "9.50", "2", "b", 1],
    [T+7, "9.50", "1", "s", 1],
])
def test_invalid_trade_through_and_duplicate_prints_release_only_on_complete_tape(row):
    w = reserve()
    a = m.tick(w, "trend", signals(), {}, books(T+60), T+60, T+61, prints=prints(row,row))
    assert a["reason"] == "unfilled"
    assert w["cash"] == w["equity"] == "100.00"
    assert not w["pending"] and not w["position"] and not w["unknown"]
    assert m.tick(w, "trend", signals(), {}, books(T+60), T+60, T+61)["reason"] == "replayed"


def test_no_reservation_reuse_retries_and_freeze():
    w = reserve()
    p = w["pending"].copy()
    available = w["cash"]
    assert m.tick(w, "trend", signals(), {}, books(T+10), T+10, T+11, prints=proof())["reason"] == "pending"
    for t,tape in [(60,None), (120,{K:dict(ok=False, rows=[])}),
                   (180,prints([T+5,"9","1","s",8],[T+8,"9","1","s",8]))]:
        a = m.tick(w, "trend", signals(), {}, books(T+t), T+t, T+t+1, prints=tape)
        assert a["reason"] == "awaiting_coverage"
        assert w["pending"] == p and w["cash"] == available and not w["unknown"]
    for t,tape in [(218,None),(300,proof())]:
        assert m.tick(w, "trend", signals(), {}, books(T+t), T+t, T+t+1, prints=tape)["reason"]=="unknown"
        assert w["unknown"]==1 and w["paused"] and w["equity"] is None
        assert w["cash"]==available and w["pending"]==p and not w["position"]


@pytest.mark.parametrize("received", [T+37, T+61, float("nan"), None])
def test_tape_must_finish_before_quote_cut_and_cover_expiry(received):
    w=reserve()
    tape=proof()
    tape[K]["received_at"]=received
    event=m.tick(w,"trend",{}, {},books(T+60),T+60,T+61,prints=tape)
    assert event["reason"]=="awaiting_coverage" and w["pending"] and not w["position"]


@pytest.mark.parametrize("stress", [False, True])
def test_exact_limit_costs_unpriced_fill_and_protection_without_decisions(stress):
    w = reserve(stress)
    p = w["pending"].copy()
    assert D(p["fee"]) == D(".12" if stress else ".06")
    assert D(p["paid"]) == D(p["qty"])*10 + D(p["fee"])
    m.tick(w,"trend",{}, {}, {}, T+60, T+61, stress)
    buy = m.tick(w,"trend",{}, {}, books(T), T+120,T+121,stress,prints=proof())
    assert buy["action"]=="buy" and buy["valuation"]=="unpriced"
    assert buy["at"]==T+38 and buy["signal_id"]==p["signal_id"]
    assert w["position"] and w["equity"] is None and not w["pending"]
    w = json.loads(s.encode(w))
    assert m.tick(w,"trend",{}, {}, books(T+180,bid_size=".001"), T+180,T+181,stress)["reason"]=="lot_or_depth"
    assert w["position"] and w["equity"] is None
    # A wide spread and no 5-minute signal must not block an executable sale.
    sale = m.tick(w,"trend",{}, {}, books(T+240,bid="9.5"),T+240,T+241,stress)
    assert sale["reason"]=="protection" and sale["parent"]==buy["signal_id"]
    assert w["closed"]==1 and w["wins"]==0 and D(w["net"])<0
    assert D(w["cash"])==D(w["equity"])==100+D(w["net"])


def test_immediate_exit_on_first_observed_bid_and_permanent_pause():
    w = reserve()
    a = m.tick(w,"trend",{}, {},books(T+60,bid="7"), T+60,T+61, prints=proof())
    assert a["action"]=="sell" and a["entry"]["action"]=="buy"
    assert a["parent"]==a["entry"]["signal_id"] and a["reason"]=="protection"
    assert w["paused"] and D(w["cash"]) < 98
    assert m.tick(w,"trend",signals(),{},books(T+300),T+300,T+301)["reason"]=="cash"


@pytest.mark.parametrize("kind",["invalidation","trailing","time"])
def test_protective_rules_at_minute_intervals(kind):
    w = reserve(stop=9.998 if kind=="trailing" else None,max_bars=1)
    buy=m.tick(w,"trend",{}, {},books(T+60),T+60,T+61,prints=proof())
    assert buy["action"]=="buy" and buy["valuation"]=="hold"
    decisions = signals(buy=False,exit=True) if kind=="invalidation" else {}
    t=T+(360 if kind=="time" else 120)
    bid="9.995" if kind=="trailing" else "10.50"
    a=m.tick(w,"trend",decisions,{},books(t,bid=bid,ask="10.51"),t,t+1)
    assert a["action"]=="sell" and a["reason"]==kind
    assert w["wins"]==int(kind!="trailing")
    assert D(w["cash"])==100+D(a["net"])


@pytest.mark.parametrize("maker",[False, True])
@pytest.mark.parametrize("change,reason",[
    (dict(ask="10.03"),"spread"),(dict(bid_size=".001"),"lot_or_depth"),
    (dict(ask_size=".001"),"lot_or_depth"),(dict(minimum="3"),"lot_or_depth"),
    (dict(step="0"),"unpriced"),(dict(bid_at=T),"unpriced"),
    (dict(min_quote="20"),"lot_or_depth"),
])
def test_entry_vetoes(change, reason, maker):
    w=m.new()
    event=m.tick(w,"trend",signals(),{},books(**change),T,T+1,maker=maker)
    assert event["reason"]==reason and w["cash"]=="100.00"
    assert not w["position"] and not w["pending"]


@pytest.mark.parametrize("maker",[False,True])
def test_expired_bar_target_and_small_cash(maker):
    assert m.tick(m.new(),"trend",signals(),{},books(T+300),T,T+301,maker=maker)["reason"]=="expired"
    assert m.tick(m.new(),"trend",signals(target=10.01),{},books(),T,T+1,maker=maker)["reason"]=="range_cost"
    w=m.new()
    w.update(cash="50",equity="50",peak="50")
    event=m.tick(w,"trend",signals(),{},books(ask="10.02"),T,T+1,maker=maker)
    assert event["action"] in ("reserve","buy") and D(event["value"])<=D("7.50")


def test_taker_parity_and_entry_conditions():
    w=m.new()
    b=m.tick(w,"trend",signals(),{},books(),T,T+1,maker=False)
    native=s.tick(s.new(),"trend",signals(),{},books(),T,T+1)
    assert b["action"]=="buy" and b["value"]==native["value"]
    assert not w["pending"] and w["position"]
    assert m.tick(w,"trend",{}, {},books(T+60,bid="9"),T+60,T+61,maker=False)["action"]=="sell"
    assert m.tick(m.new(),"trend",signals(),{},books(),T,T+1,True,False)["reason"]=="cost_or_limit"
    assert m.tick(m.new(),"trend",signals(),{},books(ask="10"),T,T+1)["reason"]=="spread"
    assert m.tick(m.new(),"cash",{}, {},books(),T,T+1)["reason"]=="cash"


def test_rank_and_tie_break_before_looking_at_fill_prices():
    other = "SOLUSD"
    for name in s.ARMS:
        if name=="cash": continue
        signal=signals(name)
        signal[other]=signal[K]
        result=m.tick(m.new(),name,signal,{None:K},books(),T,T+1)
        assert result["market"]==(K if name=="rotation" else other)
        assert result["action"]==("reserve" if name=="rotation" else "wait")
        assert result["signal_id"]
