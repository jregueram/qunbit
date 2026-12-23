from decimal import Decimal as D
from unittest.mock import patch
import pytest
import test_native_signal_pipeline88 as pipeline
from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
from paper_trading.native_currency import NativeInputError
from paper_trading.native_l2_depth88 import L2,Level
from paper_trading.native_position_protection import confirmed
from paper_trading.native_signal_pipeline import run_native_signal


@pytest.fixture
def case():
    obj=pipeline.Pipeline()
    def owner(path,*,account_scope,clock):
        return NativeRehearsalAuthority(path,account_scope="owner",clock=clock)
    with patch('test_native_epoch_authorization88.NativeRehearsalAuthority',owner):
        obj.setUp()
    try:
        obj.a.operational=True
        opened=obj.run_pipeline(lambda **kw:dict(target_fraction=.12,forecast_used=.14,
            method="fixture",input_digest="a"*64),execute=True)
        assert opened["status"]=="native_rehearsal_fill",opened
        yield obj
    finally:
        obj.doCleanups()


def tick(case, *, depth=100, veto=False, price="4.52"):
    case.now+=31
    row,bars,_=case.inputs()
    book=L2("kraken","kraken:XUSD","X","USD",case.now,
        (Level(D(price),D(depth),case.now-1),),(Level(D(price)+D(".01"),D(100),case.now-1),))
    reg=pipeline.Registry()
    reg.committee_for_external=lambda *a,**k:dict(veto=veto,factor=.5,contributors=[])
    return run_native_signal(case.a,row,bars,book,registry=reg,signal_cycle=str(case.now),
        news_fresh=False,marks={},forecast=lambda **kw:dict(target_fraction=None),execute=True)


def test_confirmed_close_with_no_forecast(case):
    assert tick(case)['status']=='native_forecast_wait'
    assert tick(case,veto=True)['status']=='native_committee_veto'
    assert case.e.verify()['positions']==1
    result=tick(case)
    assert result['status']=='native_rehearsal_fill',result
    assert result['receipt']['fill']['side']=='sell'
    assert result['decision']['evidence']['position_protection']['trigger']=='confirmed_net_loss'
    assert case.e.verify()['positions']==0 and case.e.verify()['fills']==2


def test_false_proof_does_not_authorize(case,monkeypatch):
    tick(case)
    original=case.a.authorize
    def tamper(request,ticket,signal,**kw):
        signal['position_protection']['net_pnl_usd']='-999'
        return original(request,ticket,signal,**kw)
    monkeypatch.setattr(case.a,'authorize',tamper)
    with pytest.raises(NativeInputError,match='native_loss_exit_evidence'):
        tick(case)
    assert case.e.verify()['fills']==1


def test_no_depth_no_close(case):
    tick(case)
    tick(case,depth=1)
    assert case.e.verify()['fills']==1


def test_confirmation_limits():
    prev=(1,3,'100','-3')
    assert confirmed(prev,(15,3,'100','-3.01'))
    for mark in [(2,3,'100','-5'),(181.1,3,'100','-5'),(20,2,'100','-6'),
                 (20,3,'99','-6'),(11,3,'100','-2.99')]:
        assert not confirmed(prev,mark)

def test_giveback_needs_positive_executable_profit(case):
    assert tick(case,price="5.70")["status"]=="native_forecast_wait"
    assert tick(case,price="5.62")["status"]=="native_forecast_wait"
    result=tick(case,price="5.20")
    assert result["status"]=="native_rehearsal_fill",result
    assert result["screen"]["exit_trigger"]=="net_profit_retracement"
    assert case.e.verify()["positions"]==0


def test_sudden_reversal_does_not_count_as_profit(case):
    tick(case,price="5.70")
    assert tick(case,price="4.52")["status"]=="native_forecast_wait"
    assert case.e.verify()["positions"]==1


def test_stop_needs_a_new_bar_after_sale_even_on_restart(case):
    assert tick(case)['status']=='native_forecast_wait'
    sale=tick(case)
    assert sale['receipt']['fill']['side']=='sell'
    from paper_trading.native_position_protection import last_asset_sale
    with case.a.executor.transaction() as db:
        assert last_asset_sale(db,case.a.epoch_sha,"x")==sale["receipt"]["at"]
        assert last_asset_sale(db,case.a.epoch_sha,"Y") is None
        assert last_asset_sale(db,'old',"X") is None
    def prediction(**kw):
        return dict(target_fraction=.12,forecast_used=.14,method="ridge_pqfm_cpu",input_digest="d"*64)
    blocked=case.run_pipeline(prediction,execute=True)
    assert blocked["reason"]=="entry_bar_predates_sale"
    assert case.e.verify()['fills']==2
    case.now=(int(case.now//300)+1)*300+1
    reopened=case.run_pipeline(prediction,execute=True,signal_cycle=17)
    assert reopened['status']=='native_rehearsal_fill',reopened
    assert case.e.verify()['fills']==3


def test_same_base_different_venue_and_other_campaign():
    import json, sqlite3
    from contextlib import closing
    from paper_trading.native_position_protection import last_asset_sale
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("create table native_order_fills(receipt)")
        for ep,ts,venue,side in [('abc',100,'gate','sell'),('abc',101,'mexc','buy'),
                                 ('abc',99,'kraken','sell'),('old',140,'mexc','sell')]:
            db.execute("insert into native_order_fills values(?)",
                (json.dumps(dict(epoch_sha256=ep,at=ts,fill=dict(venue=venue,side=side,base="MEME"))),))
        assert last_asset_sale(db,"abc","MEME")==100
