import json,sqlite3
import pytest
from learning import native_combinations as nc
from paper_trading.native_cutover_preflight import fingerprint
from scripts import strategy_dual as dual
from scripts.strategy_breadth import regime
import numpy as np

def samples(n):
    return [dict(start=i*nc.DAY+2,end=i*nc.DAY+6,
                 votes={k:k=='trend' and i%2==0 for k in nc.NAMES},
                 net=2. if i%2==0 else -1.,stress=1.8 if i%2==0 else -1.1) for i in range(n)]

def test_freeze_selection_and_holdout():
    rows=samples(40)
    assert nc.select(rows,40*nc.DAY-1)['state']=='collecting'
    s=nc.select(rows,40*nc.DAY)
    assert s['name']=='trend' and s['state']=='active'
    assert nc.select(rows,47*nc.DAY)['state']=='collecting'
    for r in rows[20:]:
        r['votes']['breakout']=r['votes']['trend']
        r['votes']['trend']=False
    s=nc.select(rows,40*nc.DAY)
    assert s['state']=='collecting' and s['last_test']['winner']=='trend'
    assert not s['last_test']['approved']

def test_no_validation_entry_from_training():
    rows=samples(40)
    rows[20]['start']=19*nc.DAY
    assert nc.select(rows,40*nc.DAY)['validation_days']==19

def test_suspend_on_loss():
    rows=samples(41)
    rows[-1]['net']=-5
    assert nc.select(rows,41*nc.DAY)['state']=='suspended'

def test_gate_stale_and_foreign_epoch(tmp_path,monkeypatch):
    series=[(i,32.-i,0) for i in range(32)]
    monkeypatch.setitem(nc._live,(tmp_path.resolve(),'e'),dict(at=100,name='trend',sha='digest',until=500))
    for epoch,at in [('e',99),('e',190),('e',500),('other',110)]:
        assert not nc.consult(tmp_path,epoch,series,at)['wait']
    assert nc.consult(tmp_path,'e',series,101)['wait']
    assert not nc.consult(tmp_path,'e',series[::-1],101)['wait']
    assert nc.consult(tmp_path,'e',[],101) is None

def test_partial_fills_and_costs():
    p=sqlite3.connect(':memory:')
    q=sqlite3.connect(':memory:')
    p.executescript("CREATE TABLE native_order_fills(request_id,ticket_id,receipt,digest);CREATE TABLE native_order_lifecycle(request_id,ticket_id,decision_sha);")
    q.execute('CREATE TABLE decisions(id,body)')
    study=nc.consult('.', 'e',[(i,float(i+1),0) for i in range(32)],1.)
    for i,(side,qty,gross,fee) in enumerate([('buy','2','10','0.10'),('sell','1','6','0.06'),('sell','1','7','0.07')]):
        fill=dict(market='kraken:TEST',venue='kraken',side=side,quantity=qty,gross=gross,currency='USD',fee=fee)
        receipt=dict(fill=fill,epoch_sha256='e',request_id=i,at=i+5,intent_sha256='abc')
        d=dict(market=fill['market'],at=4,action='pass',native_authorization=dict(intent_sha256='abc'),
               evidence=dict(native_forecast=dict(entry_study=study)))
        p.execute('insert into native_order_fills values(?,?,?,?)',(i,i,json.dumps(receipt),fingerprint(receipt)))
        p.execute('insert into native_order_lifecycle values(?,?,?)',(i,i,fingerprint(d)))
        q.execute('insert into decisions values(?,?)',(i,json.dumps(d)))
        done,positions=nc.series_from_ledger(p,q,'e')
        if i<2: assert not done and positions
    assert not positions and done[0]['net']==2.77 and done[0]['stress']<2.77
    q.execute("update decisions set body='{}'")
    with pytest.raises(ValueError):nc.series_from_ledger(p,q,'e')
    q.close()
    p.close()

def test_no_rule_reads_future():
    x=np.random.default_rng(83).uniform(1,2,(520,2))
    y=x.copy()
    y[320:]*=1e3
    t=np.arange(520)*86400+dual.utc('2020-01-01')
    for k,v in dual.rules(x,t).items():
        np.testing.assert_array_equal(v[:320],dual.rules(y,t)[k][:320])
    np.testing.assert_array_equal(regime(x,x,t)[:320],regime(y,y,t)[:320])

def test_delay_cost_caps():
    o=np.ones((8,2));o[4:]=2
    h=np.zeros_like(o,dtype=bool);h[2:]=True
    assert dual.simulate(o,h,2,7,0)['net']==0
    assert dual.simulate(o,~h,2,7,0)['net']==40
    r=dual.simulate(o,h,2,7,.009)
    assert r['fees']==pytest.approx(-r['net'],abs=.00001)
    assert r['net']==pytest.approx(40*(.991/1.009-1),abs=.00001)
