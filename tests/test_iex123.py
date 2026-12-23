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
        yield obj
    finally:
        obj.doCleanups()



from paper_trading import native_iex as ie
from paper_trading.native_signal_pipeline import policy_for


def tick(case,monkeypatch,price="4.99",depth=100):
    row,bars,_=case.inputs()
    op=int(case.now//300)*300
    key="alpaca_iex:AAPL"
    row.update(venue="alpaca_iex",market_key=key,market_id="AAPL",base="AAPL",session_end=op+3600)
    bars=tuple((t-63000,p,k-63000) for t,p,k in bars)
    monkeypatch.setattr(ie,"_window",(op,op+3600,op,{"AAPL":bars},bars[-1][0]))
    book=L2("alpaca_iex",key,"AAPL","USD",case.now,
        (Level(D(price),D(depth),case.now-1),),(Level(D(price)+D(".01"),D(depth),case.now-1),),
        valid_until=case.now+20)
    with pytest.raises(NativeInputError):book.validate(case.now+20)
    rules=dict(lot_step="1",min_quantity="1",min_notional="1")
    return run_native_signal(case.a,row,bars,book,registry=pipeline.Registry(),signal_cycle=str(case.now),
        news_fresh=True,marks={},traded=[1]*5,execute=True,
        forecast=lambda **kw:dict(target_fraction=.12,forecast_used=.14,method="ridge_cpu",input_digest="a"*64),
        depth_marks={("alpaca_iex",key):(book,policy_for(case.plan,row,None,case.now,operational=True),rules)})


def test_open_and_target(case,monkeypatch):
    case.now=int(case.now//300)*300+320
    result=tick(case,monkeypatch)
    assert result["status"]=="native_rehearsal_fill",result
    assert result["receipt"]["paper_cash_key"]==["kraken","USD"]
    assert case.e.verify()["positions"]==1
    case.now+=31
    result=tick(case,monkeypatch,"20")
    assert result["status"]=="native_rehearsal_fill",result
    assert result["decision"]["evidence"]["position_protection"]["trigger"]=="intraday_net_target"
    assert case.e.verify()["positions"]==0 and case.e.verify()["fills"]==2


def test_calendar_boundary_and_current_quote(monkeypatch,case):
    op=1797345000
    close=op+23400
    prev=op-63000
    bars=tuple((prev-300*i,100.,op-60) for i in reversed(range(52)))
    monkeypatch.setattr(ie,"_window",(op,close,op,{"AAPL":bars},prev))
    with patch("paper_trading.hybrid_allocation._job") as submit:
        submit.return_value.done.return_value=False
        assert ie.warm_open(op-1)=={"AAPL":"pending"}
        assert submit.call_args.args[0]["points"][-1][0]==prev
        assert ie.warm_open(op)=={}
    assert not ie.history("AAPL",op-1)
    assert ie.history("AAPL",op)==bars
    assert not ie.history("AAPL",op+300)
    assert not ie.opening("alpaca_iex:AAPL",prev,op-1,op)
    assert not ie.opening("alpaca_iex:AAPL",prev-300,op,op)
    assert ie.opening("alpaca_iex:AAPL",prev,op,op+1)
    status=dict(authenticated=True,market_open=True,state="paper_data_ready",asset_checked_at=op-100,
                next_close="2026-12-15T16:00:00-05:00",eligible_iex=["AAPL"])
    with patch("backend.alpaca_paper99.status",return_value=status):
        row=ie.eligible(case.a,op)["alpaca_iex:AAPL"]
        assert not ie.eligible(case.a,close)
        status["market_open"]=False
        assert not ie.eligible(case.a,op)
    q=dict(market_key=row["market_key"],manual_available=True,source_at=op-1,received_at=op+1,
           expires_at=op+31,bid=100,ask=101,bid_size=3,ask_size=1)
    with patch("backend.cross_assets._alpaca",return_value=[q]):
        with pytest.raises(NativeInputError):ie.top(row,lambda:op+2)
        q["source_at"]=op
        assert ie.top(row,lambda:op+2).asks[0].quantity==1
        q["source_at"]=op+3
        with pytest.raises(NativeInputError):ie.top(row,lambda:op+2)
