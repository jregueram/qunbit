"""Synthetic ledger in a temporary directory. Never sends a job or touches operational data."""
import copy,json,sqlite3
from contextlib import closing
from backend.causal_receipt import replay
from backend.qwen_peer import await_pretrade
from backend.native_quantum import ibm_readout
from engines.quantum.physical import digest
from engines.quantum.belenos_live import initialize
from tests.test_physical_guard import sample


def test_verified_estimate_and_control_tamper(tmp_path):
    d=sample()
    review=d["evidence"]["quantum_review"]
    d["native_authorization"]["intent"]=dict(fill=dict(market=d['market'],side="buy",quantity=d["quantity"],
        price="1",currency="USDT",fee="0.04",gross="4"))
    spec=dict(energies=[1.,1.,0.,1.,1.,1.,1.,1.],probabilities=[0.,0.,1.,0.,0.,0.,0.,0.],
              model_version=3,targets_pct=[0,1,5,15,30,50,75,100],hash="test",last_close_utc="1969-12-31T23:54:50+00:00")
    key=digest([d["market"],"buy",spec])
    review["input_hash"]=key
    with closing(sqlite3.connect(tmp_path/"belenos-live.sqlite3")) as db,db:
        initialize(db)
        db.execute("insert into opportunities values(?,?,?,?,?,?)",(key,d["market"],"buy",2,20,json.dumps(spec)))
    with closing(sqlite3.connect(tmp_path/"qpu-evidence.sqlite3")) as db,db:
        db.execute("""create table jobs(input_hash,created,expires,status,specs,job_id,backend,completed,counts,error,provider_finished,used_seconds)""")
        specs={d["market"]:spec}
        db.execute("insert into jobs values(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (digest(specs),3,20,'completed',json.dumps(specs),'fixture','ibm_unit_test',9,
                    json.dumps({d['market']:{"010":512}}),None,8,1))
    d["physical"]=ibm_readout(tmp_path,d['market'],'buy',(key,20,spec),10)
    assert len(d["physical"])==1
    assert not ibm_readout(tmp_path,d['market'],'buy',(key,20,spec),8)
    final=await_pretrade(tmp_path,"unit",d,lambda:12)
    assert final["action"]=="wait"
    proof=final["pretrade_consensus"]
    with closing(sqlite3.connect(tmp_path/"qwen-final.sqlite3")) as db:
        proposal=json.loads(db.execute("select body from decision_history where rowid=?",(proof['seq'],)).fetchone()[0])
    assert replay(tmp_path,"unit",final,proof,proposal)["quantity"]=="4"
    bad=copy.deepcopy(proof)
    bad["without_physical"]["proposal_hash"]="altered"
    assert not replay(tmp_path,"unit",final,bad,proposal)
    with closing(sqlite3.connect(tmp_path/"qpu-evidence.sqlite3")) as db,db:
        db.execute("update jobs set counts='{}'")
    assert not replay(tmp_path,"unit",final,proof,proposal)
