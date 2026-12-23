import numpy as np
from scripts.strategy_forward import advance
from scripts.strategy_validation import run,signals

def test_no_lookahead():
    x=np.random.default_rng(84).uniform(1,5,(360,6))
    y=x.copy()
    y[270:]*=100
    for k,v in signals(x).items():
        assert np.array_equal(v[:270],signals(y)[k][:270])

def test_costs_and_delay():
    o=np.ones((8,6))
    o[4:]=2
    h=np.zeros_like(o,dtype=bool)
    h[2:]=True
    assert run(o,h,2,7,.009)['net']==round(100*(.991**2-1),3)
    assert run(o,h,2,7,0)['net']==0
    assert run(o,~h,2,7,0)['net']==100

def test_future_orders():
    state={}
    for price,on in [(10,True),(20,False),(30,False)]:
        state=advance(state,{'test':['ETH'] if on else []},{'ETH':price})
    p=state['test']['ETH']
    assert p['trades']==2 and not p['held']
    assert abs(p['wealth']-1.5*.991**2)<1e-9

def test_no_exposure_on_flat_cash():
    prices=np.array([[1.],[100.],[.01],[3.],[1.]])
    assert run(prices,np.zeros_like(prices,dtype=bool),2,4,.009)['drawdown']==0