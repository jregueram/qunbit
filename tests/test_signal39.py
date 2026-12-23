import ast
from concurrent.futures import Future
from decimal import Decimal as D
from enum import Enum
import inspect
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch
import pytest

from paper_trading import native_signal_pipeline as pipeline, hybrid_allocation as allocation, v2_engine
from paper_trading.native_currency import NativeInputError
from paper_trading.native_epoch_execution import NativeEpochExecutor
import test_native_signal_pipeline88 as fixtures
from test_position_loss115 import case, tick
from backend import native_quantum

@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(native_quantum,"offer",lambda *a,**kw:None)

@pytest.fixture
def p():
    obj = fixtures.Pipeline()
    obj.setUp()
    try:
        yield obj
    finally:
        obj.doCleanups()


def probe(p, func, side, prediction, reg=None):
    row,bars,depth = p.inputs()
    sent = []
    def predict(**kw):
        sent.append(kw["side"])
        return prediction
    def technical(_):
        return "fixture",dict(signals={row["market_key"]:side})
    with patch.dict(func.__globals__, {"technical":technical}):
        result = func(p.a,row,bars,depth,registry=reg or fixtures.Registry(),signal_cycle=1,
                      news_fresh=True,marks={},traded=[1]*5,forecast=predict,execute=True)
    return result, sent


def test_real_flat_history_preserves_hold(p):
    row,bars,depth = p.inputs()
    flat = [(t,float(depth.top(p.now).mid),k) for t,_,k in bars]
    for func, wanted in [(pipeline.run_native_signal,"hold")]:
        got = []
        def predict(**kw):
            got.append(kw["side"])
            return dict(target_fraction=0.,forecast_used=0.)
        result = func(p.a,row,flat,depth,registry=fixtures.Registry(),signal_cycle=1,
                      news_fresh=True,marks={},traded=[1]*5,forecast=predict,execute=True)
        assert result["status"]=="native_hold" and got == [wanted]
        assert p.e.verify()["fills"] == 0


def test_real_propose_is_independent_of_probe_and_committee():
    tree=ast.parse(inspect.getsource(allocation.propose))
    assert not {x.id for x in ast.walk(tree) if isinstance(x,ast.Name)} & {"side","committee"}
    for mean in (-.1,0.,.001,.1):
        job=Future()
        job.set_result(dict(forecast=dict(combined_return_prediction=mean),variance=.1,risk_aversion=1.))
        for pos in (0.,.1,.7):
            args=dict(symbol="kraken:XUSD",closes=[(i*300,5.) for i in range(60)],
                      as_of=18000,position_fraction=pos,cash_fraction=1.-pos,
                      spread_fraction=.001,fee_fraction=.002)
            with patch.object(allocation,"_job",return_value=job):
                answers=[allocation.propose(**args,committee={},side=side) for side in ("hold","buy","sell")]
            assert answers[0]==answers[1]==answers[2]
            assert answers[0]["target_fraction"] is not None


class Code(str, Enum):
    HOLD = "hold"


@pytest.mark.parametrize("label",[None,False,True,0,1,-1,"","BUY","WAIT",{},[],Code.HOLD])
def test_invalid_never_calls_model(p, label):
    result,sent = probe(p,pipeline.run_native_signal,label,dict(target_fraction=.12,forecast_used=.12))
    assert not sent and result["reason"] == "invalid_technical_signal"
    assert result["technical_probe"]["label"] == "invalid"
    assert p.e.verify()["fills"] == 0


@pytest.mark.parametrize("label",["buy","hold","sell"])
def test_valid_serialized_labels_and_unavailable_model(p,label):
    result,sent = probe(p,pipeline.run_native_signal,json.loads(json.dumps(label)),None)
    assert sent == [label] and result["status"]=="native_forecast_wait"
    assert result["technical_probe"]["confidence"] is None
    assert p.e.verify()["fills"]==0


def test_hold_to_deliberate_model_buy_is_explained_and_authorized(p):
    prediction=dict(target_fraction=.12,forecast_used=.12,method="fixture",input_digest="c"*64)
    result,sent=probe(p,pipeline.run_native_signal,"hold",prediction)
    assert sent == ["hold","buy"] and result["status"]=="native_rehearsal_fill"
    proof = result["decision"]["evidence"]["native_forecast"]["technical_probe"]
    assert proof["label"]=="hold" and proof["proposed_side"]=="buy"
    assert proof["target"]>proof["weight"] and proof["confidence"] is None
    assert proof["rule"]=="forecast_target_vs_position" and p.e.verify()["fills"]==1


@pytest.mark.parametrize("verdict",[{},None,{"factor":1},{"veto":False,"factor":True},
                                    {"factor":1,"veto":0},{"veto":True,"contributors":[]}])
def test_veto_or_invalid_committee_never_orders(p, verdict):
    registry=SimpleNamespace(committee_for_external=lambda *a,**kw:verdict)
    result,sent=probe(p,pipeline.run_native_signal,"hold",dict(target_fraction=.12,forecast_used=.12),registry)
    assert sent==["hold"] and result["status"]=="native_committee_veto" and p.e.verify()["fills"]==0


def test_legacy_neutral_probe_never_sizes_sell(p):
    engine=object.__new__(v2_engine.Engine)
    engine.directory=p.a.directory
    engine.autonomous_paper=False
    args=("kraken:XUSD",p.inputs()[1],p.q.book,p.now)
    with patch.object(allocation,"propose",return_value={"target_fraction":.2}) as stub:
        side,proof=engine.hybrid_direction(*args,"hold",D(100),D(100),0)
        assert side=="buy" and proof["technical_probe"]["label"]=="hold"
        assert stub.call_args.kwargs["side"]=="hold"
        rejected,size=engine.hybrid_proposal(*args,"hold",{},100,100,0)
        assert size==0 and rejected["target_fraction"] is None and stub.call_count==1
        assert engine.hybrid_direction(*args,1,100,100,0)[0]=="hold" and stub.call_count==1


@pytest.mark.parametrize("absent",[None,TimeoutError()])
def test_confirmed_loss_only_tolerates_absent_snapshot(case,absent):
    assert tick(case)["status"]=="native_forecast_wait"
    def vote(*args,**kw):
        if isinstance(absent,Exception):
            raise absent
        return absent
    def missing(reg,cycle,q,side,now):
        return original(SimpleNamespace(committee_for_external=vote),cycle,q,side,now)
    original=pipeline.committee
    with patch.object(pipeline,"committee",side_effect=missing):
        closed=tick(case)
    assert closed["status"]=="native_rehearsal_fill"
    assert closed["screen"]["protection_review"] in ("committee_timeout","committee_snapshot_unavailable")
    assert closed["receipt"]["fill"]["side"]=="sell"
    assert closed["decision"]["evidence"]["position_protection"]["trigger"]=="confirmed_net_loss"
    assert case.e.verify()["positions"]==0 and case.e.verify()["fills"]==2


def test_missing_snapshot_does_not_grant_profit_sale(case):
    assert tick(case,price="5.70")["status"]=="native_forecast_wait"
    assert tick(case,price="5.62")["status"]=="native_forecast_wait"
    with patch.object(pipeline,"committee",return_value=(None,dict(status="native_committee_veto",
                      reason="committee_snapshot_unavailable",side="sell"))):
        assert tick(case,price="5.20")["status"]=="native_committee_veto"
    assert case.e.verify()["positions"]==1


def test_forecast_and_pretrade_relinquish_write_lock(p):
    from paper_trading import native_epoch_authorization as authorization
    from paper_trading.native_epoch_authorization import await_pretrade as downstream
    calls=[]
    def contest(where):
        with closing(sqlite3.connect(p.path,timeout=0)) as other:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
        calls.append(where)
    def forecast(**kw):
        contest("predict")
        return dict(target_fraction=.12,forecast_used=.12,method="fixture",input_digest="a"*64)
    def pretrade(*args):
        contest("pretrade")
        return downstream(*args)
    with patch.object(authorization,"await_pretrade",side_effect=pretrade):
        result=p.run_pipeline(forecast,execute=True)
    assert result["status"]=="native_rehearsal_fill"
    assert calls==["predict","predict","pretrade"]


def test_insufficient_debit_never_fills(p):
    ticket=p.quote("buy","99")
    signal=p.signal(ticket)
    refused=p.a.authorize("lowcash01",ticket["ticket_id"],signal)
    assert refused["grant"] is None
    assert p.e.verify()["fills"]==0


@pytest.mark.parametrize("side,quantity",[("hold","1"),("buy","0"),("sell","-1"),("buy","1.5"),("buy","101")])
def test_order_bad_side_lot_depth_never_persists(p,side,quantity):
    with pytest.raises(NativeInputError):
        p.quote(side,quantity)
    assert p.e.verify()["fills"]==0


def test_order_rejects_exchange_order_type_tif_and_explicit_price(p):
    for extra in (dict(time_in_force="GTC"),dict(order_type="limit"),dict(price="0")):
        with pytest.raises(TypeError):
            p.e.quote(p.q,"buy","1",p.p,**p.rules,**extra)
    assert p.e.verify()["fills"]==0


def test_lost_ack_replay_after_restart(p):
    t=p.quote()
    p.a.authorize("lost-ack1",t["ticket_id"],p.signal(t))
    p.e.execute("lost-ack1",t["ticket_id"],p.q,p.p,**p.rules)
    again=NativeEpochExecutor(p.path,clock=lambda:p.now,grant_reader=p.a.reader)
    r=again.execute("lost-ack1",t["ticket_id"],p.q,p.p,**p.rules)
    assert r["request_id"]=="lost-ack1" and again.verify()["fills"]==1
