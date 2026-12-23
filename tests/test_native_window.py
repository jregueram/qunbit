from paper_trading.native_window import exposure,activity
from contextlib import closing
import sqlite3


def order(t,sym,side,n):
    return dict(at=t,fill=dict(market=sym,side=side,quantity=str(n)))


def test_partial_overlapping_cross_boundary():
    rows=[(t,1,None,1,"l2_estimate",i) for i,t in enumerate([120,100,25,20])]
    fills=[order(5,"A","buy",3),order(25,"A","sell",1),order(28,"B","buy",1),
           order(35,"A","sell",2),order(40,"B","sell",1),order(110,"B","buy",1)]
    w=exposure(rows,fills,{"hold":7,"orders":5})
    assert w["spans"]==[[20,40],[110,120]]
    assert (w["invested_s"],w["buys"],w["sells"],w["flat_pct"],w["gaps"])==(30,2,3,70,1)
    assert w["evaluations"]==12
    assert exposure(rows,[order(21,"A","sell",1)],{}) is None
    assert exposure(rows[::-1],fills,{}) is None
    assert exposure(rows,[],{})["flat_pct"]==100


def test_reuse_only_closed_current_window():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE native_runtime_cycles(id,body,epoch_sha,finished)")
        db.executemany("INSERT INTO native_runtime_cycles VALUES(?,?,'e',10)",[
            (1,'{"results":[{"status":"native_hold"}]}'),
            (2,'{"results":[{"status":"native_forecast_wait"},{"status":"native_forecast_cost_veto"}]}')])
        rows=[(1,1,None,1,"l2_estimate",i) for i in (1,2)]
        counts,cache=activity(db,"e",rows,{})
        assert dict(counts)=={"hold":1,"cost":1,"data":1}
        db.execute("DROP TABLE native_runtime_cycles")
        counts,cache=activity(db,"e",rows[-1:],cache)
        assert dict(counts)=={"cost":1,"data":1} and list(cache)==[2]

