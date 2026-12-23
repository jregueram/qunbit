import pytest,json
from copy import deepcopy
from types import SimpleNamespace
from tests.test_fxbook25 import sequence,stamp,TABLE
from learning import fxbook25 as f,shadow_books as b

def test_kraken_clock(monkeypatch):
    ack,s,*_=sequence()
    ack.update(time_in=stamp(101.05),time_out=stamp(101.051))
    s["data"][0]["timestamp"]=stamp(101.06)
    pong=dict(method="pong",req_id=100000152,time_in=stamp(101.01),time_out=stamp(101.011))
    messages=iter([pong,ack,s])
    clock=[100.]
    def recv(timeout):
        clock[0]+=.03
        return json.dumps(next(messages))
    def pause(x):clock[0]+=x+.001
    monkeypatch.setattr(b.time,"sleep",pause)
    ws=SimpleNamespace(send=lambda _:None,recv=recv)
    (key,ccy,base,q,_,at,_),=b.receive(ws,TABLE,lambda:clock[0],req_id=152,probe=True)
    entry=dict(market=key,currency=ccy,base=base)
    b.verify(entry,q,at)
    assert at>=101.06 and len(q['l2_proof']['ack'])==7
    for idx in range(7):
        wrong=deepcopy(q)
        wrong['l2_proof']['ack'][idx]+=3
        with pytest.raises(ValueError):b.verify(entry,wrong,at)

@pytest.mark.parametrize("proof",[[101,100.1,99.9,99.95,100.4,100.401,100.99],
 [103,100.1,99.9,99.95,102.94,102.95,102.99],[101,100.1,99.9,100.2,101,101,101],
 [101,100.1,99.9,99.95,float("nan"),100.94,101]])
def test_unsafe_clock(proof):
    with pytest.raises(ValueError):f.bound(proof,100)
