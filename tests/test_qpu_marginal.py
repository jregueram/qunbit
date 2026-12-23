from contextlib import closing
from hashlib import sha256
import json
import sqlite3
from unittest.mock import patch

import pytest

from engines.quantum.tuna_research93 import CIRCUIT,checked_receipt
from learning.hybrid_tournament_v93 import Tournament
from learning.timed_probes import observe
from scripts import qpu_marginal as q
from tests.test_paired15 import snapshot,mark


def test_missing_files_are_unavailable_and_are_not_created(tmp_path):
    result = q.report(tmp_path)
    assert result["order_authority"] is False
    assert result["external_calls"]==0
    assert result["tuna9"]["status"]=="unavailable"
    assert result["paired_15m"]["status"]=="not_installed"
    assert not list(tmp_path.iterdir())


def test_tuna_receipt_scope_freshness_and_hash(tmp_path):
    folder = tmp_path/"qi-independent-research"
    folder.mkdir()
    raw = dict(job_id=77,final_result=dict(shots_requested=128,shots_done=128,results={"00":67,"11":55,"01":6}))
    receipt=checked_receipt(77,raw)
    key=sha256(("Tuna-9"+CIRCUIT+"128").encode()).hexdigest()
    with closing(sqlite3.connect(folder/"tuna.sqlite3")) as db,db:
        db.execute("create table jobs(key text,backend text,backend_id integer,job_id integer,status text,updated real,result text)")
        db.execute("insert into jobs values(?,'Tuna-9',6,77,'completed',999,?)",(key,json.dumps(raw)))
    status=dict(checked_at=1000,backends=[dict(id=6,name="Tuna-9",enabled=True,physical=True,qubits=9,status="calibrating")],
                status="authenticated",queue_verified=True,bell_receipt=receipt)
    path=folder/"status.json"
    path.write_text(json.dumps(status))
    result=q.tuna(tmp_path,1001)
    assert result["verified_bell"] and result["shots"]==128 and result["even"]==122
    assert result["queue_confirmed"] and result["backend_state"]=="calibrating"
    assert not result["financial_reuse_confirmed"] and not result["execution_authority"]
    assert not q.tuna(tmp_path,1601)["queue_confirmed"]
    assert not q.tuna(tmp_path,998)["verified_bell"]
    status["bell_receipt"]["sha256"]="changed"
    path.write_text(json.dumps(status))
    assert not q.tuna(tmp_path,1050)["verified_bell"]
    assert "job_id" not in json.dumps(result)


def test_marginal_ablation_handles_redundant_ceiling_and_missing_qpu():
    e=dict(votes=[True,True,True,False,True,False],spent="9.98",physical=[
         dict(provider="IBM Quantum",limit=1),dict(provider="IQM Resonance",limit=15)])
    pnl=[123,123,123,0,123,0]
    assert list(q.without_one(e,pnl))==[("IBM Quantum",True,-123),("IQM Resonance",False,0)]
    e["physical"][1]["limit"]=1
    assert list(q.without_one(e,pnl))==[("IBM Quantum",False,0),("IQM Resonance",False,0)]
    e["votes"][3]=None
    assert not list(q.without_one(e,pnl))


def test_marginal_shadow_excludes_unverified_or_immature(tmp_path):
    with closing(Tournament(tmp_path).connect()) as db,db:
        observe(db,snapshot(),readings=[dict(provider="IBM Quantum",input_hash="a"*64,received=11999,expires=12330,limit=1)])
        mark(db)
    assert q.economy(tmp_path,13000)["counts"]=={}
    assert q.economy(tmp_path,13300)["counts"]["unverified"]==1
    with patch.object(q,"verified_rows",return_value=True):
        result=q.economy(tmp_path,13300)
    assert result["counts"]["verified"]==1
    score=result["by_quote_and_provider"]["USD"]["IBM Quantum"]
    assert score["pairs"]==score["changed"]==1
    assert score["pnl_delta_micro"]<0
    assert "input_hash" not in json.dumps(result)


def test_prediction_requires_mature_known_price_and_authentic_provenance():
    row=dict(id="case",provider="IBM",backend="fixture",job="hidden",symbol="kraken:XUSD",available=991,
             input_hash="input",counts="{}",ideal=.5,residual=.1,shots=512,source="source")
    features={"case":tuple(row.values())}
    row.update(policy=q.hist.GUARD,frozen=995,forecast_at=995,entry_at=1200,exit_at=1500,known=1501,observed=1501,
               opening=100.,closing=101.,classical=.012,hybrid=.015,actual=.01,classical_error=.002,hybrid_error=.005)
    assert q.validate_prediction(row,features,1501)
    assert not q.validate_prediction(row,features,1500)
    assert not q.validate_prediction(dict(row,source="swapped"),features,1501)
    assert not q.validate_prediction(dict(row,forecast_at=1200,frozen=1200),features,1501)
    assert not q.validate_prediction(dict(row,hybrid_error=0),features,1501)
    assert q.forecast_metrics([(.012,.015,.01)])["delta_mae_pp"]==pytest.approx(-.3)
