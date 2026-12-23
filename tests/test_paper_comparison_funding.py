import json
import sqlite3
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from learning.native_exit_variants import compare_path
from learning.native_shadow import SCHEMA, record
from learning.native_shadow_models import execution, fit_depth
from learning.native_shadow_basket import compare
from paper_trading.native_cash_trial import quote_trial, CROSS
from paper_trading.native_currency import NativeQuote, NativeInputError
from paper_trading.v2_market import Book
from tests.test_native_shadow import book


def test_partial_is_one_sale_and_keeps_remainder_through_endpoint():
    points=[(0,1,.46,.47),(60,.4,.15,.16),(120,3,1.47,1.46)]
    result=compare_path(points,10,60)
    assert result["partial_usd"]==pytest.approx(1.61)
    assert result["volatility_usd"]==3
    for missing in [(60,.4,None,.16),(60,.4,.15,None)]:
        assert compare_path([points[0],missing,points[-1]],10,60)["partial_usd"] is None


def test_volatility_uses_past_window_and_observed_price_on_gap_down():
    past=[(60*i,i*.2,None,None) for i in range(7)]
    path=past+[(420,-.4,None,None),(480,3,None,None)]
    result=compare_path(path,10)
    assert result["volatility_at"]==420 and result["volatility_usd"]==-.4
    assert compare_path(past+[(800,-.4,None,None)],10)["volatility_at"] is None


def test_proposed_size_rejected_by_depth_and_below_lot_is_not_a_probe(tmp_path):
    db=sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    row=dict(base="A",venue="gate",quote="USDT",quantity_step="1",min_quantity="1",min_quote="1")
    bars=[(0,1,0),(300,1.1,300),(600,1.05,600)]
    sizing=dict(side="buy",requested_quantity="18",requested_quote="19",venue_cash="2",minimum_quote="1")
    result=dict(screen=dict(sizing=sizing),side="buy",status="native_no_feasible_order",reason="entry_venue_cash_below_minimum")
    record(db,tmp_path,"e","1",row,bars,book(600),600,601,result)
    sizing["requested_quantity"]="0"
    record(db,tmp_path,"e","2",row,bars,book(620),620,621,result)
    assert db.execute("select cycle,probe_qty,probe_source from observations").fetchall()==[("1","18","model_requested_quantity")]
    assert db.execute("select feasible from labels").fetchall()==[(0,)]
    assert db.execute("select count(*) from sizing_outcomes").fetchone()==(2,)
    assert execution(db,"e")["cohorts"]["model_requested_quantity"]["insufficient_visible_depth"]==1


def test_model_requires_both_classes_at_decision_sizes():
    db=sqlite3.connect(":memory:");db.executescript(SCHEMA)
    for t in range(40):
        db.execute("insert into observations values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   ("e",str(t),"gate:X",t,t,"buy","hold",None,None,"10","proposed_quantity","1",json.dumps([0.]*9),None,120,None))
        db.execute("insert into labels values(?,?,?,?,?,?,?)",("e",str(t),"gate:X","buy",t+1,1,0))
    assert fit_depth(db,"e",50) is None
    db.execute("update labels set feasible=0 where cycle='39'")
    db.execute("update observations set probe_source='standard_probe_10_USDT' where cycle='39'")
    assert fit_depth(db,"e",50) is None


def test_funding_conservation_cost_scenarios_and_stale_cross():
    cash={("kraken","USD"):D("39.76"),("gate","USDT"):D("1.02"),("mexc","USDT"):D(".92")}
    b=Book(D(".9991"),D(".9992"),D(100),D(100),100,100,100)
    q=NativeQuote(*CROSS,b);rules=dict(lot_step=".01",min_quantity="1",min_notional="1")
    result=quote_trial(cash,q,100,".05",rules)
    assert result["status"]=="shadow_quote" and len(result["scenarios"])==3
    prev=D(-1)
    for alt in result["scenarios"]:
        cost=D(alt["valuation_cost_usd"])
        assert prev<cost and D(alt["kraken_usd"])>=0
        assert min(map(D,alt["available_usdt"].values()))>1
        assert D(alt["kraken_usd"])+sum(map(D,alt["available_usdt"].values()))*b.bid+cost==cash["kraken","USD"]+D("1.94")*b.bid
        prev=cost
    assert cash["kraken","USD"]==D("39.76")
    with pytest.raises(NativeInputError):quote_trial(cash,q,9999,".05",rules)


def test_constraint_projection_preserves_raw_result():
    raw=json.dumps([.01,0,0,.1,.01,.001])
    result=compare([(m,raw) for m in ["gate:A","gate:B","mexc:A","mexc:B"]])
    venues=[m.split(":")[0] for m in result["simulated_qaoa"]]
    assert len(venues)==len(set(venues)) and 0<result["feasible_probability"]<=1
    assert result["energy_gap"]>=0 and not result["physical"]
