from decimal import Decimal as D
from unittest.mock import patch

import pytest
import test_usd139 as wallet
from paper_trading.entry_loss27 import assess, stress_components
from paper_trading.native_currency import NativeQuote, FeePolicy
from paper_trading.v2_market import Book
from test_native_economics import db, book, NativeScanTerms, POLICY, T, rules


def bars(previous=10):
    return [(T-300*(31-i), previous if i == 30 else 10, T-300*(31-i)) for i in range(32)]


def terms(db, currency="USD", age=1, minimum=1, bid="9.99", policy=POLICY):
    q, depth = book(currency=currency, many=True, bid=bid)
    fx = NativeQuote("kraken","kraken:USDTZUSD","USDT","USD",
                     Book(D(".9999"),D("1"),D(100),D(100),T-age,T-age,T-age))
    return NativeScanTerms(db,q,depth,cash=100,equity=100,held=0,policy=policy,
                           rules=rules(minimum),now=T,side="buy",stress_fraction=.001,
                           protect_entry=True,on_demand=True,fx=fx)


def test_negative_returns_only_and_no_signal_leakage():
    for last in (1, 10000):
        shock, n, movement, drop = stress_components([100]*28+[90,100,80,last])
        assert shock == D(".025").sqrt() and n == 2
        assert drop == max(0,1-D(last)/80)
    assert stress_components([1]*32) == (0,0,0,0)


@pytest.mark.parametrize("prior,last,reason", [
    (10, 9.7, "entry_loss_stress27"), (10, 15, None),
    (12, 12, "entry_loss_stress27"), (100, 100, "entry_loss_stress27")])
def test_signal_decline_and_prior_upside_risk(db,prior,last,reason):
    series = bars(prior)
    series[-1] = (T,last,T)
    result = assess(terms(db),series,1)
    assert result["reason"] == reason
    assert D(result["prior_downside"]) == 0
    assert D(result["shock"]) == max(D(result["last_drop"]), D(result["prior_movement"]))


def test_monotone_risk_for_rallies_and_drops():
    for level in (1, 10, 30, 50, 100, 120, 300):
        for close in (1, 10, 30, 50, 100, 120, 300):
            history = [100]*29+[level,100,close]
            negative, _, movement, drop = stress_components(history)
            shock = max(negative, movement, drop)
            assert shock >= negative and shock >= 1-D(close)/100
            assert movement == stress_components(history[:-1]+[1])[2]


@pytest.mark.parametrize("bad", [bars()[:-1], bars("NaN"), bars(0),
                                 bars()[:-1]+[(T,10,T+1)], bars()[:-1]+[(T-1,10,T)]])
def test_unverifiable(db,bad):
    assert assess(terms(db),bad,1)["reason"] == "entry_loss_unverified"


@pytest.mark.parametrize("spent,ok", [("4",True),("4.01",False),("5",False)])
def test_consumed_depth_not_reused(db,spent,ok):
    db.execute("insert into native_depth_usage values('kraken','kraken:XUSD','sell','9.99',?,?)",(spent,T))
    before = db.total_changes
    check = assess(terms(db),bars(),1)
    assert check["reason"] == (None if ok else "entry_exit_depth27")
    assert db.total_changes == before and not check["execution_authority"]


@pytest.mark.parametrize("bid,ok", [("9.69",False),("9.70",False),("9.71",True)])
def test_exact_stop_is_not_safe(db,bid,ok):
    policy = FeePolicy(D(0),D(0),D(0),D(".01"))
    check = assess(terms(db,bid=bid,policy=policy),bars(),1)
    assert D(check["floor_usd"]) == D("9.70")
    assert check["reason"] == (None if ok else "entry_loss_stress27")


def test_fx_and_minimum(db):
    assert assess(terms(db),bars("9.9"),1)["reason"] is None
    assert assess(terms(db,"USDT"),bars("9.9"),1)["reason"] == "entry_loss_stress27"
    assert assess(terms(db,"USDT"),bars(),1)["reason"] is None
    assert assess(terms(db,"USDT",30),bars(),1)["reason"] == "entry_loss_unverified"
    assert assess(terms(db,minimum="9.95"),bars("9.9"),1)["reason"] == "entry_loss_unverified"
    db.execute("insert into native_depth_usage values('kraken','kraken:USDTZUSD','sell','0.9999','99',?)",(T,))
    assert assess(terms(db,"USDT"),bars(),1)["reason"] == "entry_loss_unverified"


def test_owner_veto_before_ticket_then_normal_buy_and_sale(tmp_path,monkeypatch):
    original = wallet.run_native_signal
    outcomes = []
    def exercise(a,row,series,book,**kw):
        if not outcomes:
            adverse = list(series)
            t,p,k = adverse[-20]
            adverse[-20] = (t,p*.90,k)
            with patch.object(a.executor,"quote",side_effect=AssertionError("unexpected ticket")):
                veto = original(a,row,adverse,book,**kw)
            assert veto["reason"] == "entry_loss_stress27" and veto["screen"]["selected"] is None
            assert wallet.balances(a) == {wallet.eur.USD:D(100)}
        result = original(a,row,series,book,**kw)
        trace = result["screen"].get("allocation_trace", {})
        if not outcomes:
            assert trace["liquidation27"]["reason"] is None and trace["entry_guard"]["shadow_only"]
        else:
            assert "liquidation27" not in trace
        outcomes.append(result["receipt"]["fill"]["side"])
        return result
    monkeypatch.setattr(wallet,"run_native_signal",exercise)
    wallet.test_sweep(tmp_path,monkeypatch,"USDT",False)
    assert outcomes == ["buy","sell"]
