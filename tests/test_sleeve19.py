import sqlite3
import pytest
from learning import observer19 as watcher, sleeve19 as sim
from decimal import Decimal as D
from types import SimpleNamespace
from contextlib import closing

T=36000


def books(t=T,**overrides):
    return {sim.BTC:dict(dict(step=".001",minimum=".001",min_quote=".5",
        bid="9.99",ask="10",bid_size="8",ask_size="8",bid_at=t+1,ask_at=t+1,received=t+1),**overrides)}


def decision(**changes):
    return {sim.BTC:{"trend":dict(dict(buy=True,valid=True,exit=False,score=.01,
                           reason="test",max_bars=24),**changes)}}


def test_no_double_spend_restart_protection_and_deferred_exit():
    w=sim.new()
    a=sim.tick(w,"trend",decision(),{},books(),T,T+1)
    assert a["action"]=="buy" and D(a["value"])<=15
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(watcher.SCHEMA)
        tick=dict(bar=T,at=T+1,wallets={"trend":w})
        first=watcher.save(db,"",tick)
        with pytest.raises(sqlite3.IntegrityError):watcher.save(db,"",tick)
        bar,parent,state=watcher.restore(db)
        assert bar==T and parent==first and state["trend"]==w
        w=state["trend"]
        sim.tick(w,"trend",decision(),{},books(T+300),T+300,T+301)
        assert w["position"]["signal_id"]==a["signal_id"]
        assert sim.tick(w,"trend",{}, {},books(T+600,bid_size=".001"),T+600,T+601)["reason"]=="lot_or_depth"
        assert w["equity"] is None and w["position"]
        sale=sim.tick(w,"trend",{}, {},books(T+900,bid="9"),T+900,T+901)
        assert sale["reason"]=="protection" and sale["parent"]==a["signal_id"]
        assert D(w["cash"])==100+D(sale["net"]) and not w["position"]
        db.execute("update ticks set digest='bad'")
        with pytest.raises(ValueError):watcher.restore(db)


@pytest.mark.parametrize("edit", [dict(bid_at=T),dict(ask_at=T+2),dict(bid_size="0"),dict(bid="12"),dict(step="0")])
def test_no_old_future_crossed_or_invalid_book(edit):
    w=sim.new()
    assert sim.tick(w,"trend",decision(),{},books(**edit),T,T+1)["reason"]=="unpriced"
    assert w==sim.new()


def test_expiry_and_stress():
    w=sim.new()
    assert sim.tick(w,"trend",decision(),{},books(T+300),T,T+301)["reason"]=="expired"
    assert sim.tick(w,"trend",decision(),{},books(),T,T+1,True)["reason"]=="cost_or_limit"
    assert w==sim.new()


def test_same_prices_different_signal_then_depth_veto():
    w=sim.new()
    assert sim.tick(w,"trend",decision(buy=False),{},books(),T,T+1)["action"]=="wait"
    assert sim.tick(w,"trend",decision(),{},books(ask_size=".01"),T,T+1)["reason"]=="lot_or_depth"
    assert w==sim.new()
    assert sim.tick(w,"trend",decision(),{},books(),T,T+1)["action"]=="buy"


def test_recovery_to_wallet_and_liquidity_veto():
    from test_variants19 import candles, recovery
    values = candles(recovery())
    def run(arr, size):
        proposals,ranks=sim.decide({sim.BTC:dict(ohlcv=arr,known=T)},T)
        return sim.tick(sim.new(),"fast",proposals,ranks,
                        books(bid="103.49",ask="103.5",bid_size=size),T,T+1)
    assert run(values,"1")["action"]=="buy"
    assert run(values,".001")["reason"]=="lot_or_depth"
    for x in values:x[3]=80
    assert run(values,"1")["action"]=="wait"


def test_ticker_clock_and_worker(monkeypatch):
    monkeypatch.setattr(watcher,"request_json",lambda *args:{"error":[], "result":{sim.BTC:[
        [T,1,3,1,2,1,9,1],[T+300,1,5,1,4,2,1,1]]}})
    assert watcher.candles(sim.BTC)["ohlcv"]==[[T+300,1.,3.,1.,2.,9.]]
    assert watcher.launch(SimpleNamespace(engine=None)) is None
