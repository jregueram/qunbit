from decimal import Decimal as D
from dataclasses import replace
import pytest

import test_native_signal_scan88 as fixture
from paper_trading import usd139
from paper_trading.native_currency import FeePolicy, NativeQuote
from paper_trading.native_valuation import amounts, charge
from paper_trading.entry_cost40 import FX_POLICY, explain, gross_for
from paper_trading.entry_search40 import floor, headroom
from paper_trading.v2_market import Book
from test_universe40 import product

@pytest.mark.parametrize("amount",[".01","5","24.95","24.96","25","25.01","90.02","250.03"])
@pytest.mark.parametrize("rate",[".001",".002",".008"])
def test_minimal_gross(amount,rate):
    policy=replace(FX_POLICY, fraction=D(rate))
    target=D(amount)
    g=gross_for(target,policy)
    assert g-charge(g,policy)>=target
    prev=g-D(".01")
    assert prev-charge(prev,policy)<target


def cross(bid="0.99872",size=500,age=1):
    t=fixture.NOW-age
    return NativeQuote("kraken","kraken:USDTZUSD","USDT","USD",
                       Book(D(bid),D(bid)+D(".00001"),D(size),D(size),t,t,t))

@pytest.fixture
def example():
    case=fixture.NativeScan()
    case.setUp()
    try:
        yield case
    finally:
        case.doCleanups()


def usdt(case, fx):
    case.p=FX_POLICY
    case.d=replace(case.d,venue="gate",market="gate:X_USDT",currency="USDT")
    case.q=NativeQuote(case.d.venue,case.d.market,case.d.base,case.d.currency,case.d.top(fixture.NOW))
    return case.terms(on_demand=True,fx=fx)

@pytest.mark.parametrize("quote",["USD","USDT"])
@pytest.mark.parametrize("size",["1","2","7"])
def test_minimum_average_bid_after_all_fees_and_cents(example,quote,size):
    example.p=FeePolicy(D(".008"),D(".05"),D(".0005"),D(".01"))
    t=example.terms(on_demand=True) if quote=="USD" else usdt(example,cross())
    n=t.db.total_changes
    r=explain(t,size,selected=True)
    assert r["status"]=="priced" and not r["execution_authority"]
    assert t.db.total_changes==n
    assert (D(r["fx_fees_usd"])>0)==(quote=="USDT")
    assert D(r["debit_usd"])-D(r["instant_exit_usd"])==D(r["roundtrip_usd"])
    assert sum(D(r[k]) for k in ("asset_fees_usd_at_mid","spread_usd_at_mid",
        "depth_slip_rounding_usd_at_mid","fx_fees_usd","fx_spread_slip_rounding_usd"))==D(r["roundtrip_usd"])
    for label,cents in (("break_even_average_bid",0),("positive_cent_average_bid",1)):
        goal=D(r["debit_usd"])+D(cents)/100
        def proceeds(p):
            _,g,f=amounts("sell",D(size)*p,t.policy)
            return g-f if quote=="USD" else D(usd139.convert("USDT",g-f,t.fx,t.now)["delta_usd"])
        p=D(r[label])
        assert proceeds(p+D("1e-18"))>=goal
        assert proceeds(p-D("1e-18"))<goal

@pytest.mark.parametrize("bad",[None,cross(size=2),cross(age=35)])
def test_rejects_fx_holes(example,bad):
    t=usdt(example,bad)
    r=explain(t,"2",selected=False)
    assert r["status"]!="priced" and "positive_cent_average_bid" not in r
    assert t.db.total_changes==0

def test_protected_sell_and_unknown_capacity(example):
    assert explain(example.terms(side="sell"),"1",selected=True)["status"]=="unavailable"
    for positions,value in [(None,100),([],0),([],"NaN"),([],True)]:
        assert not headroom(2000,1,positions,value)
    assert headroom(2000,1,[],"100.00")


def test_fixed_fee_can_change_route_preference():
    usa=product("X")
    usdt=product("X",venue="gate",quote="USDT")
    assert floor(usa,D("10"))<floor(usdt,D("10"))
    assert floor(usa,D("25"))>floor(usdt,D("25"))


@pytest.mark.parametrize("net",[".30","9.95","24.98","25.03","100.10"])
def test_fx_inverse_matches_frozen_settlement(net):
    fx=cross()
    n=D(net)
    q=gross_for(n,FX_POLICY)/(fx.book.bid*(1-FX_POLICY.slippage))
    for offset in (D("1e-12"),D("-1e-12")):
        settled=usd139.convert("USDT",q+offset,fx,fixture.NOW)
        assert (D(settled["delta_usd"])>=n)==(offset>0)
