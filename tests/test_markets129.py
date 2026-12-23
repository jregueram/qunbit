"""Preserve booked accounting. Test rate isolation and deadlines with a fake clock."""
import json
import sqlite3
from decimal import Decimal as D

import pytest

from learning import discard_followup as follow, cost_study as watch, market_study
from strategies import market_terms as terms
from paper_trading.native_l2_depth88 import L2, Level
from scripts.replay_markets129 import trade, stats


T=30000
M="dukascopy:EURUSD"
ROW=dict(venue="dukascopy",market_key=M,base="EUR",quote="USD",
         min_quantity=1,min_quote=1,quantity_step=1)


def db():
    conn=sqlite3.connect(":memory:")
    conn.executescript(follow.SCHEMA)
    return conn


def book(t=T,qty=1200):
    return L2("dukascopy",M,"EUR","USD",t,
              (Level(D("1.1020"),D(qty),t),),(Level(D("1.1021"),D(qty),t),),valid_until=t+10)


def entry(size=1200,known=T):
    bars=[(T-300*i,1.10-.001*i,known) for i in reversed(range(7))]
    data=follow.entry(ROW,book(qty=size),{},T+1)
    data["market129"]=terms.capture(ROW,bars,book(qty=size),data,T+1)
    return data


def test_minimum_and_stress_are_distinct():
    assert terms.charges(terms.FX,1000,D(1100),D(1110))==D(".08")
    with pytest.raises(ValueError):
        terms.charges(terms.FX,999,D(1100),D(1110))
    x=terms.result(terms.FX,1000,D("1.001"),D("1.003"),D(".004"))
    assert x["net"]==D(".918") and x["stress"]<0
    assert x["net"]==x["gross"]-x["fees"]-x["slip"]
    assert entry()["market129"]["qty"]==1000
    assert not entry(size=999)["market129"]
    assert not entry(known=T+2)["market129"]


def test_nms_rounds_each_category_once_without_fictitious_floor():
    assert terms.charges(terms.IEX,1,D(90),D(91))==D(".02")
    assert terms.charges(terms.IEX,1,D(700),D(700))==D(".03")
    with pytest.raises(ValueError):
        terms.charges(terms.IEX,D("1.5"),D(90),D(91))
    with pytest.raises(KeyError):
        terms.charges("other",1,D(90),D(91))


def test_deadlines_under_continuous_backlog(monkeypatch):
    c=db()
    data=entry()
    for i in range(50):
        c.execute("INSERT INTO probes VALUES(?,?,?,?,?,?,'pending',NULL,NULL)",
                  ('x',i,M,T+1,T+301,json.dumps(data)))
        market_study.schedule(c,'x',i,M,data)
    assert c.execute("SELECT COUNT(*) FROM cost_watch").fetchone()==(3,)
    clock=[T+902]
    c.execute("UPDATE probes SET due=?",(clock[0]-1,))
    assert len(follow.ready(c,'x',clock[0]))==4
    monkeypatch.setattr(follow.time,"time",lambda:clock[0])
    monkeypatch.setattr(follow,"reference",lambda *a: ROW)
    monkeypatch.setattr(follow,"fetch_l2",lambda row: book(clock[0]-2))
    follow.longer(c,"x",None,None)
    follow.longer(c,"x",None,None)
    assert c.execute("SELECT tries,state FROM cost_watch WHERE seconds=900").fetchone()==(1,"pending")
    clock[0]+=3
    follow.longer(c,"x",None,None)
    assert c.execute("SELECT tries,state FROM cost_watch WHERE seconds=900").fetchone()==(2,"measured")
    report=market_study.summary(c,"x",T,clock[0]+1)
    assert any(r["minutes"]==15 and r["n"]==1 for r in report["rows"])
    assert not watch.summary(c,"x",T,clock[0]+1)["rows"]
    assert not market_study.summary(c,"y",T,clock[0]+1)["rows"]


def test_measured_requires_new_depth_within_window():
    z=entry()["market129"]
    for size,delta in ((999,1),(1000,-1),(1000,31)):
        assert terms.evaluate(z,["1.105",str(size),T+delta],T,T+32) is None
    assert terms.evaluate(z,["1.105","999",T],T,T+1) is None
    assert terms.evaluate(z,["1.105","1000",T-1],T,T+1) is None
    assert terms.evaluate(z,["1.105","1000",T],T,T+1)["net"]>0
    assert "channel" in z["signals"]


def test_replay_exit_and_missing_are_distinct():
    day={t:dict(o=100,c=100) for t in range(600,661,5)}
    day[615]["c"]=115
    day[625]["o"]=101
    day[660]["o"]=120
    x=trade(day,600,660)
    assert 0<x["net"]<1
    del day[625]
    assert trade(day,600,660) is None
    assert stats([("d","s",None)])=={"cases":1,"n":0}


def test_ordered_retry_and_older_probes():
    c=db()
    for i,stamp in enumerate((T,T-2,None)):
        c.execute("INSERT INTO probes VALUES(?,?,?,?,?,?,'pending',?,NULL)",
                  ('x',i,M,T-300,T,'{}',stamp))
    assert [r[0] for r in follow.ready(c,'x',T)]==[1,2]
    assert [r[0] for r in follow.ready(c,'x',T+1)]==[0,1,2]

def test_full_iex_share_qualification_and_early_close():
    row=dict(ROW,market_key="alpaca_iex:AAPL",base="AAPL",venue=terms.IEX,session_end=T+1200)
    depth=L2(terms.IEX,row["market_key"],"AAPL","USD",T,
             (Level(D("99.98"),D(50),T),),(Level(D("100.01"),D(50),T),),valid_until=T+10)
    bars=[(T-300*i,100-i,T) for i in reversed(range(7))]
    e=follow.entry(row,depth,{},T+1)
    z=terms.capture(row,bars,depth,e,T+1)
    assert z["qty"]==1 and z["horizons"]==[300,900]
    assert not terms.capture(dict(row,session_end=T+305),bars,depth,e,T+1)
    assert not terms.capture(dict(row,base="QQQ"),bars,depth,e,T+1)
    assert not terms.capture(row,bars[1:],depth,e,T+1)


def test_late_cached_book_never_gets_labelled():
    c=db()
    market_study.schedule(c,"x",3,M,entry())
    calls=[]
    def fetch(m):
        calls.append(m)
        return book(T+902)
    watch.tick(c,"x",T+902,fetch,lambda:T+932,dispatch=True)
    watch.tick(c,"x",T+933,fetch,lambda:T+933,dispatch=True)
    assert calls==[M]
    assert c.execute("SELECT state FROM cost_watch WHERE seconds=900").fetchone()==("missing",)


def test_cross_section_requires_benchmark_and_cash_limit():
    from scripts.session_challenge129 import signals
    x=dict(close=75,move=.01,rv=2,high=74,bounce=.01,gap=.02)
    assert not signals({"AAPL":x,"NVDA":x})
    m=signals({"SPY":dict(x,close=700),"AAPL":x,"NVDA":dict(x,close=101,move=-.03)})
    assert m["leader"]=="AAPL" and m["flush"]=="NVDA"
    assert "SPY" not in m.values()
