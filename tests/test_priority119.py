import json,sqlite3
from contextlib import closing
from paper_trading.market_feedback119 import closed,feedback
from backend.peer_priority119 import earlier,prefer
from backend.pool_resources import DIRECTION


def test_history():
    def row(t,side,qty,value):
        return dict(epoch_sha256="A",at=t,fill=dict(market="gate:X",base="X",currency="USDT",
                        quantity=str(qty),gross=str(value),fee="1",side=side))
    events=[row(10,"buy",2,100),row(11,"sell",1,51),row(12,"sell",1,51),
            row(14,"buy",1,10),row(15,"sell",1,15)]
    assert not list(closed(events[:2]))
    rows=list(closed(events))
    assert rows[0]["net"]=="-1"
    assert feedback(rows,"gate:X","X",13)["size_factor"]==.9
    assert feedback(rows,"other:X","X",13)["size_factor"]==.95
    assert feedback(rows,"gate:X","X",16)["size_factor"]==1
    assert feedback(rows,"gate:X","X",10)["samples"]==0


def test_route():
    def allow(ms,age):
        return prefer(DIRECTION,100-age,400,dict(telemetry=dict(sample_at=99,
                      sample_input_tokens=100,sample_elapsed_ms=ms)),100)
    assert allow(1500,2) and not allow(6000,2) and allow(6000,60)


def test_timed(tmp_path):
    d=dict(side="buy",market="X",native_authorization=dict(account_scope="owner",intent=dict(epoch_sha256="E")),
           evidence=dict(native_forecast=dict(bar_sha256="h",model_input_digest="m")),
           at=100,pretrade_required=dict(owner="a",devices=["p"]))
    def check(now):
        return earlier(tmp_path,d,"a",["p"],2,now)[0]
    with closing(sqlite3.connect(tmp_path/"qwen-devices.sqlite3")) as db,db:
        db.executescript("create table devices(owner,device,last_seen); insert into devices values('a','p',100);")
    with closing(sqlite3.connect(tmp_path/"qwen-final.sqlite3")) as db,db:
        db.executescript("create table decision_history(at,body);create table peer_leases(seq,owner,device,received,expires,opinion);")
        assert check(101)=="defer"
        db.execute("insert into decision_history values(100,?)",(json.dumps(d),))
        db.execute("insert into peer_leases values(1,'a','p',115,120,'WAIT')")
        db.commit()
        assert check(114)=="defer" and check(116)=="veto"
        db.execute("update peer_leases set opinion='PASS'")
        db.commit()
        assert check(117)=="reviewed"
        db.execute("update peer_leases set received=121")
        db.commit()
        assert check(125)=="timeout"
        d["native_authorization"]["intent"]["epoch_sha256"]="B"
        assert check(125)=="defer"
        d["side"]="sell"
        assert check(125)=="native"


def test_late_bar_routes_by_enqueue_time(tmp_path,monkeypatch):
    from backend import cooperative_compute as work
    now=1800000000
    monkeypatch.setattr(work.queue.time,'time',lambda:now)
    def profile(ms):
        return dict(input_token_budget=1976,max_prompt_bytes=1816,
                    telemetry=dict(sample_at=now,sample_input_tokens=120,sample_elapsed_ms=ms))
    for delay in (52,64,12,190):
        directory=tmp_path/str(delay)
        directory.mkdir()
        payload=dict(instrument="BTC",returns_bp=[11,-5,12],end=now-delay)
        with closing(work.queue.connect(directory)) as db,db:
            work.queue.enqueue(db,work.POOL,DIRECTION,payload,ttl=300-delay)
            work.queue.enqueue(db,work.POOL,work.KIND,payload,ttl=180)
        slow=profile(6095)
        fast=profile(2246)
        assert work.claim_public(directory,'slow',slow,android=True)['kind']==work.KIND
        if delay==52:
            assert work.claim_public(directory,'fast',fast,android=True)['kind']==DIRECTION
        else:
            now+=min(45,300-delay-90)-1
            assert not work.claim_public(directory,'other',slow,android=True)
            now+=1
            assert work.claim_public(directory,'other',slow,android=True)['kind']==DIRECTION
    assert prefer(DIRECTION,now,now+60,slow,now)
    slow['telemetry']['sample_at']=None
    assert prefer(DIRECTION,now,now+200,slow,now)
