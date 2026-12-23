import sqlite3
from decimal import Decimal as D
from types import SimpleNamespace
import numpy as np
from learning.native_shadow import record,SCHEMA
from learning.native_shadow_models import walk_forward,quantum_features
from learning.native_shadow_exits import paired
from learning.native_shadow_basket import capture
from paper_trading.native_l2_depth88 import L2,Level


def book(t,size=10,stamp=None):
    observed=t if stamp is None else stamp
    return L2("gate","gate:A_USDT","A","USDT",t,(Level(D("1"),D(size),observed),),
              (Level(D("1.01"),D(size),observed),))


def test_observed_labels_require_new_book_same_epoch_and_quantity(tmp_path):
    db=sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    row=dict(base="A",venue="gate",quote="USDT",quantity_step="1",min_quantity="1",min_quote="1")
    bars=[(0,1,0),(300,1.1,300),(600,1.05,600)]
    def emit(t,epoch="e",size=10,stamp=None):
        record(db,tmp_path,epoch,str(t),row,bars,book(t,size,stamp),t,t+1,{"status":"native_hold"})
    emit(600);emit(620,stamp=601);emit(622,"other")
    assert db.execute("select count(*) from labels").fetchone()==(0,)
    emit(625,size=5);emit(635)
    assert db.execute("select side,probe_qty from observations where cycle='600' order by side").fetchall()==[("buy","9"),("sell","10")]
    assert db.execute("select feasible,slippage_bps from labels where cycle='600'").fetchall()==[(0,None),(0,None)]
    capture(db,"e","600")
    assert db.execute("select count(*) from baskets").fetchone()==(1,)


def test_purged_walk_forward_never_uses_unavailable_labels():
    rows=[(t,t+1000,[t%3,1],.01) for t in range(90)]
    assert walk_forward(rows)["test_samples"]==0
    ready=[(t,t+2,[t%3,1],.01) for t in range(90)]
    result=walk_forward(ready)
    assert result["test_samples"]==50 and max(v for k,v in result["mae"].items() if k!="zero")<1.e-6
    assert np.allclose(quantum_features(np.zeros((1,2))),quantum_features(np.zeros((1,2))))


def test_exit_maturity_never_crosses_inventory_change():
    assert paired([("a",0,10,1,1),("b",300,10,2,2)])["matched_intervals"]==0
    assert paired([("a",0,10,1,1),("a",361,10,2,2)])["matched_intervals"]==0
    assert paired([("a",0,10,1,1),("a",300,10,2,2)])["matched_intervals"]==1


def test_tail_circuit_has_empirical_control_and_uses_train_thresholds():
    from learning.native_shadow_circuits import joint_tail,reservoir
    out=joint_tail(np.array([[i,i] for i in range(60)]),np.array([[2,2],[50,50]]))
    assert abs(out["born_probability"]-out["empirical_control_probability"])<1e-12
    assert np.linalg.norm(reservoir([1.,1.02,1.04]))<=1.000001


def test_subset_gap_and_physical_lane_are_explicit():
    import json
    from learning.native_shadow_basket import compare
    rows=[("gate:A",json.dumps([.001,0,0,.1,.01,.001])),
          ("gate:B",json.dumps([.001,0,0,.2,.01,.001]))]
    result=compare(rows)
    assert result["exact"]==["gate:B"] and result["energy_gap"]>=0 and not result["physical"]


def test_physical_join_rejects_a_measurement_for_a_different_proposal(tmp_path):
    import json,time
    from engines.quantum.belenos_live import connect,initialize
    from learning.native_shadow import reconcile
    db=sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    at=time.time()
    with connect(tmp_path) as source:
        initialize(source)
        source.execute("insert into opportunities values(?,?,?,?,?,?)",("wrong","gate:A","buy",at-10,at+30,"{}"))
        source.execute("insert into submissions values(?,?,?,?,?)",("wrong",at-8,"completed","79351c66-f0ba-4651-9af0-89a8bac32040",""))
        source.execute("insert into results values(?,?,?,?,?,?,?,?,?)",("wrong","gate:A","buy",at+30,at-2,"79351c66-f0ba-4651-9af0-89a8bac32040","qpu:belenos","{}","{}"))
    db.execute("insert into observations(epoch,cycle,market,side,physical_hash,expires) values(?,?,?,?,?,?)",
               ("e","1","gate:A","buy","wrong",at+30))
    reconcile(db,tmp_path)
    assert db.execute("select count(*) from hardware").fetchone()==(0,)


def test_paired_physical_features_and_cold_start():
    from learning.native_shadow_circuits import pauli_z
    from learning.native_shadow_models import execution
    assert pauli_z([0,1,0,0])==[-1,1]
    db=sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    out=execution(db,"epoch")
    assert out["paired_physical_inputs"]["hardware"]["n"]==0


def test_late_physical_job_cannot_be_a_predictor():
    import json
    from learning.native_shadow_models import execution
    db=sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    for t in (100,110,130):
        db.execute("insert into observations values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   ("e",str(t),"gate:X",t,t,"buy","hold",None,None,"1","probe","1",
                    json.dumps([0.]*9),"h",120,.5))
        db.execute("insert into labels values(?,?,?,?,?,?,?)",("e",str(t),"gate:X","buy",t+30,1,.05))
    db.execute("insert into hardware values(?,?,?,?,?,?,?)",("h","qpu:belenos","j",105,.5,1,120))
    db.execute("insert into projections values(?,?,?)",("h","[0,1]","[0.1,0.9]"))
    paired=execution(db,"e")["paired_physical_inputs"]
    assert {v["n"] for v in paired.values()}=={1}

def test_live_probabilities_frozen_before_observed_labels():
    from learning.native_shadow_models import fit_depth,freeze_depth
    import json
    db=sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    for t in range(40):
        db.execute("insert into observations values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   ("e",str(t),"gate:X",t,t,"buy","hold",None,None,"1","probe","1",json.dumps([.1]*9),None,120,None))
        db.execute("insert into labels values(?,?,?,?,?,?,?)",("e",str(t),"gate:X","buy",t+1,t%2,.05))
    model=fit_depth(db,"e",38)
    assert model[-1]==37
    freeze_depth(db,"e","39","gate:X",model,39.5)
    assert db.execute("select frozen,trained_through from forecasts").fetchone()==(39.5,37)
