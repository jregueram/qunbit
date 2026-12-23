"""Virtual transport only. An unrelated late market cannot erase a timely FX book."""
from types import SimpleNamespace
import json
import pytest
from learning import shadow_books as b
from tests.test_fxbook25 import sequence,stamp,prove,R,ROW


def mixed(monkeypatch,*,late=False,extra=False,bad=False,missing_ack=False):
    ack,s,x,y=sequence()
    rows=[dict(method="pong",req_id=100000152,time_in=stamp(100.01),time_out=stamp(100.011))]
    if not missing_ack:rows.append(ack)
    if bad:y["data"][0]["checksum"]+=1
    rows.extend([s,x,y])
    if extra:
        a,t,*_=sequence()
        a["result"]["symbol"]=t["data"][0]["symbol"]="X/USD"
        t["data"][0]["timestamp"]=stamp(100.12)
        rows.extend([a,t])
    clock=[0.]
    def recv(timeout):
        if not rows:
            clock[0]+=timeout+.002
            raise TimeoutError
        item=rows.pop(0)
        clock[0]+=4.01 if late and item is y else .035
        return json.dumps(item)
    monkeypatch.setattr(b,"time",SimpleNamespace(monotonic=lambda:clock[0]))
    sock=SimpleNamespace(send=lambda _:None,recv=recv)
    answers=b.receive(sock,b.batch_rows([R,ROW]),lambda:100+clock[0],req_id=152,probe=True)
    return answers,clock[0]


def test_fx_survives_unrelated_timeout(monkeypatch):
    answers,elapsed=mixed(monkeypatch)
    assert len(answers)==1 and elapsed<.5
    assert prove(answers[0])["bid_size"]=="8"


def test_batch_still_includes_timely_auxiliary(monkeypatch):
    answers,_=mixed(monkeypatch,extra=True)
    assert [o[0] for o in answers]==[R["market_key"],ROW["market_key"]]
    prove(answers[0])


@pytest.mark.parametrize("fault",["bad","late","missing_ack"])
def test_no_relaxation(monkeypatch,fault):
    assert mixed(monkeypatch,**{fault:True})[0]==[]
