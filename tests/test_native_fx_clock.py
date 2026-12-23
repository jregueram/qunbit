from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from paper_trading import native_market_context as context,kraken_snapshot97 as snapshot,usd139
from paper_trading.native_l2_depth88 import L2,Level
from paper_trading.native_currency import NativeInputError
from paper_trading.native_discovery import ClosingWatch,discover
from test_native_discovery import owner, row, Catalog, NOW

def fake_l2(r,age=0):
    return L2(r['venue'],r['market_key'],r['base'],r['quote'],NOW,
                (Level(D(".9999"),D(200),NOW),),(Level(D("1"),D(200),NOW-age),))

def routes():
    return row("X"),row("USDT",venue="kraken",market_key="kraken:USDTZUSD",market_id="USDTZUSD")

@pytest.mark.parametrize("age,need_refresh",[(2,False),(23,True),(30,True),(55.6,True)])
def test_conversion_book_is_fit_for_settlement(tmp_path,monkeypatch,age,need_refresh):
    m,x=routes()
    cat=Catalog([m,x])
    book=fake_l2(x,age)
    cat._native_depth_cache={x["market_key"]:book}
    def rest(r,clock):
        return book if r==x else fake_l2(r,38)
    ws=Mock(return_value=fake_l2(x,1))
    monkeypatch.setattr(context,"fetch_l2",rest)
    monkeypatch.setattr(snapshot,"fetch_snapshot",ws)
    with owner(tmp_path) as a:
        _,market,_,fx,_=context.market_context(a,cat,m,fetch=rest)
        assert ws.called==need_refresh
        assert fx.book.ask_at==NOW-(1 if need_refresh else age)
        assert market.asks[0].at==NOW-38
        assert D(usd139.convert("USDT",D("-10"),fx,NOW)["delta_usd"]) < -10

@pytest.mark.parametrize("age,fault,accepted",[(27,"snapshot_rate_limit",True),
        (30,"snapshot_rate_limit",False),(28,"snapshot_checksum",False),(53,"snapshot_unavailable",False)])
def test_fallback_cannot_refresh_time_or_ignore_bad_proof(tmp_path,monkeypatch,age,fault,accepted):
    m,x=routes()
    def rest(r,clock):return fake_l2(r,age if r==x else 1)
    monkeypatch.setattr(context,"fetch_l2",rest)
    monkeypatch.setattr(snapshot,"fetch_snapshot",Mock(side_effect=NativeInputError(fault)))
    with owner(tmp_path) as a:
        if accepted:
            assert context.market_context(a,Catalog([m,x]),m,fetch=rest)[3].book.ask_at==NOW-age
        else:
            with pytest.raises(NativeInputError):
                context.market_context(a,Catalog([m,x]),m,fetch=rest)

def test_stale_socket_and_rest_are_rejected(tmp_path,monkeypatch):
    m,x=routes()
    def rest(r,clock):return fake_l2(r,35 if r==x else 1)
    monkeypatch.setattr(context,"fetch_l2",rest)
    monkeypatch.setattr(snapshot,"fetch_snapshot",Mock(return_value=fake_l2(x,32)))
    with owner(tmp_path) as a,pytest.raises(NativeInputError,match="native_conversion_stale"):
        context.market_context(a,Catalog([m,x]),m,fetch=rest)

def test_prior_close_rotation_uses_only_completed_intervals():
    w=ClosingWatch()
    def ask(t,price,last=None,status="below_cost",received=None):
        product=row(bid=price,ask=price+.001,status=status,received_at=t if received is None else received,
                    expires_at=t+70,batch_model={"changes":[0.]*8})
        return discover(Catalog([product]),t,{("mexc","USDT")},{},last or {},{},lambda r:False,1,w)
    assert not ask(1180,1.)
    assert not ask(1481,1.05)
    assert not ask(1492,1.12,received=1495)
    assert not ask(1501,1.06,status="stale")
    found=ask(1505,1.08)
    assert 490<found[0]["previous_move_bps"]<510 and found[0]["bid"]==1.08
    assert not ask(1535,1.08,last={"mexc:XUSDT":1506})
    assert not ask(1801,1.08)
    assert not ask(2600,1.08)
    assert 1200 not in w.endpoints
