import pytest
import numpy as np
from agents.quantum_allocation import AUTONOMOUS_TARGETS,assess
from engines.quantum.native_angles import angles,calibrated,resolvable
from engines.quantum.tournament import probabilities
from backend import native_quantum as nq

@pytest.mark.parametrize("strength",[-.75,-.15,-.035,0.,.04,.1,.156,.29,.37,.61,.9])
def test_angles_preserve_objective_and_cost(strength):
    x=np.array(AUTONOMOUS_TARGETS)/100
    e=(.5*x*x-strength*x).tolist()
    spec=dict(energies=e,model_version=3,targets_pct=AUTONOMOUS_TARGETS,probabilities=[.125]*8)
    out=calibrated(spec,AUTONOMOUS_TARGETS)
    assert out["energies"]==spec["energies"]
    if out is not spec:
        assert out["probabilities"]==probabilities(e,3,out['gamma'],out['beta'])
        assert np.argmin(e)==np.argmax(out["probabilities"])
        assert abs(sum(out["probabilities"])-1)<1e-12
        assert out["expected_energy"]<np.mean(e)
        assert resolvable(out)
    else:
        assert not resolvable(spec)

def test_never_uses_ideal_as_provider(tmp_path,monkeypatch):
    from types import SimpleNamespace
    t=99900
    bars=[(t-i*300,100+i*.4,t-i*300+1) for i in range(31,-1,-1)]
    op=nq.prepare('epoch','mexc:TUSDT','buy',bars,t+5)
    assert op
    key=(tmp_path.resolve(),'epoch','mexc:TUSDT','buy',nq.fingerprint(bars))
    monkeypatch.setitem(nq._ready,key,op)
    fc=dict(bar_sha256=key[-1],allocation_trace=dict(effective_target=.25))
    auth=SimpleNamespace(directory=tmp_path,epoch_sha='epoch')
    rows,review=nq.consult(auth,key[2],key[3],fc,t+5,False)
    assert not rows and review["status"]=="no_timely_verified_readout"

def test_flat_no_vote():
    assert angles((0.,)*8) is None
    assert angles((float('nan'),)*8) is None


def test_shared_offer_for_shadow_and_signal(tmp_path,monkeypatch):
    import sqlite3,time
    from contextlib import closing
    from tests.test_native_shadow import book
    from learning.native_shadow import record,SCHEMA
    from engines.quantum import belenos_decision
    now=int(time.time()//300)*300+10
    monkeypatch.setattr(time,"time",lambda:now)
    # Find a resolvable p=1 distribution with a changed angle in fixed toy inputs.
    for i in range(1,60):
        bars=[(now-10-300*j,1+j*i/10000.+(j%2)*.01,now-10-300*j) for j in range(31,-1,-1)]
        op=nq.prepare('test','gate:A_USDT','buy',bars,now)
        if op and op[2]['gamma']!=assess(bars,now,AUTONOMOUS_TARGETS)['gamma']:
            break
    else:raise AssertionError('no calibrated circuit')
    belenos_decision.offer(tmp_path,op,'gate:A_USDT','buy',now,True)
    row=dict(base="A",venue="gate",quote="USDT",quantity_step="1",min_quantity="1",min_quote="1")
    result=dict(side='buy',status='native_no_feasible_order',screen=dict(allocation_trace=dict(effective_target=.2)))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA)
        record(db,tmp_path,"test","123",row,bars,book(now),now,now,result)
        assert db.execute('select physical_hash from observations').fetchone()==(op[0],)
    with closing(sqlite3.connect(tmp_path/'belenos-live.sqlite3')) as db:
        assert db.execute('select input_hash from opportunities').fetchall()==[(op[0],)]
