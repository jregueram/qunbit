import pytest
from scripts.strategy_rotation import schedule,run,ANCHOR,DAY,date

def test_causal_at_rebalance_and_held_until_next():
    t=[ANCHOR+(i-220)*DAY for i in range(285)]
    x=[10+.005*i for i in range(len(t))]
    y=[5-.001*i for i in range(len(t))]
    h=schedule(t,[x,y])
    assert h[:220]==[None]*220 and h[220]==0
    x[221:]=[1.]*(len(t)-221)
    rechecked=schedule(t,[x,y])
    assert rechecked[:248]==h[:248] and rechecked[248] is None
    with pytest.raises(ValueError):schedule(t[:-1],[x,y])

def test_entry_and_exit_prices_have_a_full_delay():
    times=[ANCHOR+i*DAY for i in range(6)]
    history=[[t,10.,10.,8.] for t in times]
    prices=[history,history]
    answer=run(prices,[0,0,None,None,None,None],2,5,.014)
    assert answer["entries"]==1
    assert [k[0] for k in answer["trades"]]==[date(times[2]),date(times[4])]
    assert answer["net"]==pytest.approx(-answer["fees"])
    assert answer["low_dd"]<answer["dd"]<0
    cash=run(prices,[None]*6,2,5,.014)
    assert cash["fees"]==cash["net"]==cash["dd"]==0
    passive=run(prices,[None]*6,2,5,.014,True)
    assert passive["entries"]==2 and passive["fees"]==pytest.approx(answer["fees"])
    switch=run(prices,[0,1,1,1,1,1],2,5,.014)
    assert [(t[1],t[2]) for t in switch["trades"]]==[("SOL","buy"),("SOL","sell"),("ADA","buy"),("ADA","sell")]
    assert switch["net"]==pytest.approx(-switch["fees"])
