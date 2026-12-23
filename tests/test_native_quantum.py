from types import SimpleNamespace
import time
import pytest
from backend import native_quantum as nq
from agents import opportunity_routing as routing
from engines.quantum.physical import Physical, ASYNC_PAPER


@pytest.mark.parametrize("side",["buy","sell"])
def test_native_request_and_advisory(tmp_path,monkeypatch,side):
    now=time.time()
    last=int(now//300)*300
    bars=[[last-i*300,100+i*.4,last-i*300+1] for i in range(31,-1,-1)]
    now=last+30
    monkeypatch.setattr(time,"time",lambda:now)
    physical=Physical(tmp_path,default=ASYNC_PAPER)
    physical.enabled=True
    market="kraken:TESTUSD"
    authority=SimpleNamespace(directory=tmp_path,epoch_sha="epoch")
    op=nq.prepare("epoch",market,side,bars,now,physical)
    assert physical.latest[0]==nq.digest({market:op[2]})
    assert nq.prepare("epoch",market,side,[[last-32*300,99,last-32*300+1]]+bars,now)==op
    assert nq.prepare("other",market,side,bars,now)!=op
    assert not physical.latest[-1]
    key=(tmp_path.resolve(),"epoch",market,side,nq.fingerprint(bars))
    monkeypatch.setitem(nq._ready,key,op)
    fc=dict(bar_sha256=key[-1],allocation_trace={"effective_target":.25})
    def consult(**kwargs):
        return nq.consult(authority,market,side,fc,kwargs.get("at",now),kwargs.get("protected",False))
    assert not consult()[0]
    def response(*args):
        return [dict(provider="test",target_pct=0 if side=="buy" else 50)]
    monkeypatch.setattr(nq.paper_limits,"readings",response)
    rows,review=consult()
    assert review["status"]=="disagree" and review["binding"] is False
    d=dict(market=market,side=side,at=now,action="pass",physical=rows,
           evidence=dict(quantum_review=review,source_roles=[]))
    result=routing.review(tmp_path,"rid",d,now,"digest")
    assert result["impact"]=="quantum_context" and 7 in result["requested_roles"]
    assert not consult(protected=True)[0] and not consult(at=op[1])[0]
    fc["bar_sha256"]="wrong"
    assert not consult()[0]
