"""Network, hardware scheduling and proof checks. No external services."""
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import patch
import json
import secrets
import sqlite3
import time

import pytest

from agents.sources import SourceCache, PUBLIC_TLS
from backend import cooperative_compute as coop, research_pool as lab, volunteer_compute as volunteers
from backend import station, news_vectors, quantum_audit
from backend.identity import Denied
from engines.inference import compute_queue as queue
from engines.inference.host_capacity import sizing
from engines.quantum import market_pool
from paper_trading.scientific_worker import current_worker


def enroll(root,family="web"):
    token=secrets.token_hex(32)
    volunteers.enroll(root,dict(credential=token,family=family,cores="3-4",consent=True))
    return dict(credential=token)


def claim(root,credential,n=lab.MAX_RATE):
    return volunteers.perform(root,"claim",dict(**credential,research_v1=True,limits=dict(hourly=n,model=False)))["job"]


def age(root,seconds=60):
    with closing(queue.connect(root)) as db,db:
        db.execute("UPDATE jobs SET created=created-?",(seconds,))


def submit(root,credential,job,proof):
    return volunteers.perform(root,"complete",dict(**credential,id=job["id"],token=job["token"],result=proof))


def test_dedicated_web_exact_receipts_legacy_rate_and_revocation(tmp_path):
    with pytest.raises(Denied):
        claim(tmp_path,dict(credential=secrets.token_hex(32)))
    token=enroll(tmp_path)
    values=[1,-2,3,0,0,7]*20
    queue.submit(tmp_path,coop.POOL,lab.history.KIND,dict(returns_bp=values,instrument="hidden",private="hidden"))
    age(tmp_path)
    assert volunteers.perform(tmp_path,"claim",token)["job"] is None
    with pytest.raises(Denied):
        claim(tmp_path,enroll(tmp_path,"iphone"))
    assert claim(tmp_path,token,0) is None
    with pytest.raises(Denied):
        claim(tmp_path,token,lab.MAX_RATE+1)
    job=claim(tmp_path,token)
    assert job["payload"]==dict(returns_bp=values)
    assert claim(tmp_path,token)==job
    proof=lab.history_result(values)
    assert proof["moments"][0]==[9,63]
    for bad in (dict(starts=proof["starts"]), dict(proof,moments=[[9,True]]),dict(proof,starts=[False])):
        with pytest.raises(Denied):
            submit(tmp_path,token,job,bad)
    for _ in range(2):
        assert submit(tmp_path,token,job,proof)["accepted"]
    queue.submit(tmp_path,coop.POOL,lab.NEWS,dict(rows=[[1,1,2],[3,1,2]],extra="not public"))
    assert claim(tmp_path,token,1) is None
    new=claim(tmp_path,token)
    assert set(new["payload"])=={"rows"}
    assert volunteers.perform(tmp_path,"revoke",token)["revoked"]
    with pytest.raises(Denied):
        submit(tmp_path,token,new,lab.news_result(new["payload"]["rows"]))
    assert claim(tmp_path,enroll(tmp_path))["id"]==new["id"]


def test_news_bounded_dedup_and_local_takeover(tmp_path):
    now=time.time()
    data=[dict(title="ECB rates inflation",secret="private"),dict(title="ECB rates inflation")]
    row=dict(data=data,timestamp=now,digest=SourceCache.digest(data))
    (tmp_path/"agent-public-sources.json").write_text(json.dumps(dict(news=row,finance=row)))
    assert lab.offer_news(tmp_path,coop.POOL,now)==lab.offer_news(tmp_path,coop.POOL,now)
    assert lab.offer_news(tmp_path,coop.POOL,now+3600) is None
    tok=enroll(tmp_path)
    job=claim(tmp_path,tok)
    assert "ECB" not in str(job) and "private" not in str(job)
    assert lab.news_result(job["payload"]["rows"])==dict(articles=2,similar_pairs=1,topics=[2,2,0,0,0])
    age(tmp_path)
    lab.cover(tmp_path,coop.POOL,Event())
    assert not lab.snapshot(tmp_path,coop.POOL,now+5).get("news")
    with closing(queue.connect(tmp_path)) as db,db:
        db.execute("update jobs set lease_until=?",(now-1,))
    lab.cover(tmp_path,coop.POOL,Event())
    with pytest.raises(Denied):
        submit(tmp_path,tok,job,lab.news_result(job["payload"]["rows"]))
    result=lab.snapshot(tmp_path,coop.POOL,now+5)
    assert result["news"]["similar_pairs"]==1
    assert result["counts"]==[dict(kind=lab.NEWS,state="completed",source="local",n=1)]


def test_bounds_and_real_isolation():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    import ssl
    assert PUBLIC_TLS.check_hostname and PUBLIC_TLS.verify_mode==ssl.CERT_REQUIRED
    assert sizing(22,16000)==(8,7)
    assert sizing(22,2800)[0]==sizing(4,10000)[0]==1
    gate=Barrier(4)
    def task(_):
        w=current_worker()
        gate.wait(timeout=5)
        assert current_worker() is w
        return id(w)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(set(pool.map(task,range(4))))==4


def test_bge_semantic_and_malformed_vectors():
    v=[1.]+[0.]*1023
    assert news_vectors.compare([v,v],2)["similar_pairs"]==1
    with pytest.raises(ValueError):
        news_vectors.compare([v,[float("nan")]*1024],2)


def test_shadow_readout_tampering_is_never_valid(tmp_path):
    import hashlib
    p=tmp_path/market_pool.FOLDER
    p.mkdir()
    item=dict(market="gate:X_USDT",input_hash="1"*64,last_close=900,known=905,
              spec=dict(energies=[0,1,2,3],probabilities=[.7,.1,.1,.1]))
    values=[item]
    code=market_pool.stable
    digest=hashlib.sha256(code([market_pool.PROTOCOL,900,values]).encode()).hexdigest()
    tag="qunbit-market-"+digest[:36]
    result=market_pool.classify([{"00":512}],values)
    with closing(sqlite3.connect(p/"market.sqlite3")) as db,db:
        db.executescript(market_pool.SCHEMA)
        db.execute("INSERT INTO screens VALUES(900,910,'',1,?,?,'submitted',400)",(code(values),digest))
        db.execute("INSERT INTO jobs VALUES(?,900,911,'completed','job','ibm_fez',933,2,?)",(tag,code(result)))
    report=quantum_audit.ibm_batches(tmp_path,920,1000)
    assert report["shots"]==512 and report["since_epoch"]==1 and not report["order_authority"]
    with closing(sqlite3.connect(p/"market.sqlite3")) as db,db:
        db.execute("UPDATE jobs SET result='[]'")
    assert quantum_audit.ibm_batches(tmp_path,920,1000)["invalid"]==1


def test_first_receipt_matches_actual_usd_test_pipeline(tmp_path,monkeypatch):
    # Existing controlled USD/USDT round-trip fixture, including its tamper check.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent))
    import test_usd139
    seen=[]
    real=test_usd139.run_native_signal
    def check(authority,*args,**kwargs):
        result=real(authority,*args,**kwargs)
        receipt=result["receipt"]
        now=receipt["at"]
        data=station.paper(authority.directory,0,now+1)
        first=data["first_after_update"]
        assert first and first["decision"]["verified"] and first["execution"]=="paper"
        assert first["decision"]["physical_references"]==0
        assert station.paper(authority.directory,now+1,now+2)["first_after_update"] is None
        seen.append(first["receipt_sha256"])
        return result
    monkeypatch.setattr(test_usd139,"run_native_signal",check)
    test_usd139.test_sweep(tmp_path,monkeypatch,"USDT",False)
    assert len(seen)==2 and seen[0]==seen[1]


def test_private_trace_cannot_leak_message():
    from backend.local_diagnostics import location
    try:
        raise OSError(22,'private account and session')
    except OSError as error:
        trace=location(error)
        assert 'errno=22' in trace and 'test_zbook_station.py@' in trace
        assert 'private account' not in trace and str(Path.cwd()) not in trace


def test_inaccessible_chat_leaves_ciphertext_and_other_turns_intact(tmp_path,monkeypatch):
    from backend import qwen_conversation as chat, qwen_panel
    def decode(raw):
        if raw==b"unavailable":
            raise OSError(22,"protected by previous Windows account")
        return raw.decode()
    monkeypatch.setattr(chat,"seal",str.encode)
    monkeypatch.setattr(chat,"unseal",decode)
    monkeypatch.setattr(qwen_panel,"telemetry",lambda path: {})
    chat.ingest(tmp_path,"owner","unavailable","1",answer="old")
    chat.ingest(tmp_path,"owner","partial","2",answer="unavailable")
    chat.ingest(tmp_path,"owner","new","3",answer="readable")
    result=qwen_panel.status(tmp_path,"owner")
    assert result["unavailable_turns"]==2
    assert [v["text"] for v in result["chat"]]==["new","readable"]
    assert qwen_panel.status(tmp_path,"other")["unavailable_turns"]==0
    with pytest.raises(Denied):
        chat.ingest(tmp_path,"owner","replacement","1",answer="replaced")
    with closing(chat.connect(tmp_path)) as c:
        assert c.execute("SELECT question,answer FROM turns WHERE id='1'").fetchone()==(b"unavailable",b"old")


def test_research_cache_only_covers_aggregates(tmp_path,monkeypatch):
    from backend.server import Application
    from types import SimpleNamespace
    from threading import Lock
    from learning import hybrid_tournament_v93 as tournament
    app=SimpleNamespace(_study_cache={},_study_lock=Lock(),engine=SimpleNamespace(directory=tmp_path,clock=time.time))
    with patch.object(tournament,"report",return_value={}) as query:
        for _ in range(3):
            assert set(Application.study_metrics(app,False))=={"research_as_of","hybrid_research","native_learning"}
        assert query.call_count==1
        stamp,value=app._study_cache[False]
        app._study_cache[False]=(stamp-31,value)
        Application.study_metrics(app,False)
        assert query.call_count==2


def test_ibm_remote_comparison_preserves_restrictions():
    from scripts.verify_station_receipts import reconcile
    from types import SimpleNamespace
    counts=[{"00":500,"01":12}]
    backend=type("IBMRetiredBackend",(),dict(name="ibm_previous",is_mock=False,
                 configuration=lambda self:SimpleNamespace(simulator=False)))()
    retired=SimpleNamespace(job_id=lambda:"archived",tags=["tag"],instance=None,status=lambda:"DONE",
                 backend=lambda:backend,result=lambda:[SimpleNamespace(data=SimpleNamespace(
                     meas=SimpleNamespace(get_counts=lambda:counts[0])))],metrics=lambda:{})
    def poll(key,device,tag):
        if key=="archived":
            raise ValueError("missing_instance")
        return "completed",counts,None,2
    provider=SimpleNamespace(poll=poll,instance="open",service=SimpleNamespace(job=lambda key:retired))
    proof=reconcile(provider,[("a","job1","ibm_current","tag",counts),
                              ("b","job2","ibm_current","tag",[{"00":512}]),
                              ("c","archived","ibm_previous","tag",counts)])
    assert [x["verified"] for x in proof]==[True,False,False]
    assert proof[2]["readout_matches"] and not proof[2]["instance_reported"]
    assert "job1" not in json.dumps(proof)


def test_observer_wait_states(tmp_path,monkeypatch):
    from scripts import station_status
    snapshot=dict(deployed=1,at=500)
    current=dict(epoch_sha256="e",mode="operational_paper",halted=False,last_cycle=900,finished=490,
                 observations={},ledger={"fills":0},first_after_update=None)
    monkeypatch.setattr(station,"snapshot",lambda root:snapshot)
    monkeypatch.setattr(station,"paper",lambda *args:current)
    assert station_status.verify(tmp_path,510)["state"]=="waiting"
    assert station_status.verify(tmp_path,710)["state"]=="stale"
    current.update(halted=True)
    assert station_status.verify(tmp_path,510)["state"]=="halted"
    current.update(halted=False,first_after_update={"decision":{"verified":False}})
    assert station_status.verify(tmp_path,510)["state"]=="review_decision"
    current["first_after_update"]["decision"]["verified"]=True
    assert station_status.verify(tmp_path,510)["state"]=="verified"

