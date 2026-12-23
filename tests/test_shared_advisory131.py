"""Auxiliary public compute is interchangeable, scoped and deadline-bound."""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from backend import cooperative_compute as work, mobile_capacity as cap, pool_resources as resources
from backend.identity import Denied


BAR = 1797376200
NOW = BAR + 100


def profile(rate):
    stats = {} if rate is None else dict(sample_input_tokens=rate*10, sample_elapsed_ms=10000, sample_at=NOW)
    return dict(protocol=1, cpu_class="extended", runtime_id=cap.RUNTIME, model_id=cap.MODEL,
                model_sha256=cap.DIGEST, context_tokens=2048, max_output_tokens=8, safety_tokens=64,
                counting_mode="gguf-exact", telemetry=stats)



def submit(root,kind=work.KIND):
    payload=dict(instrument="BTC",returns_bp=[1,-4,5],end=NOW)
    return work.queue.submit(root,work.POOL,kind,payload,ttl=180)


def test_statistics_are_exclusive_and_recovered(monkeypatch,tmp_path):
    monkeypatch.setattr(work.queue.time,"time",lambda:NOW)
    submit(tmp_path)
    with ThreadPoolExecutor(2) as workers:
        tasks=list(workers.map(lambda w: work.claim_android(tmp_path,"owner",w),["phone","pad"]))
    assert sum(t is not None for t in tasks)==1
    task=next(t for t in tasks if t)
    assert set(task["payload"])=={"instrument","returns_bp","end"}
    assert task["expires"]==NOW+work.LEASE
    monkeypatch.setattr(work.queue.time,"time",lambda:NOW+work.LEASE)
    new=work.claim_android(tmp_path,"owner","any")
    assert new["id"]==task["id"] and task["token"]!=new["token"]
    result=work.summarize(task["payload"]["returns_bp"])
    previous=work.android_id("owner","phone" if tasks[0] else "pad")
    with pytest.raises(Denied):
        work.complete_public(tmp_path,previous,task["id"],task["token"],result)
    key=work.android_id("owner","any")
    with pytest.raises(Denied):
        work.complete_public(tmp_path,key,new["id"],new["token"],dict(result,sum_bp=200))
    for _ in range(2):
        assert work.complete_public(tmp_path,key,new["id"],new["token"],result)["accepted"]
    assert resources.snapshot(tmp_path,NOW+13)["numerical_receipts"]==1


def test_only_fitting_public_work(monkeypatch,tmp_path):
    monkeypatch.setattr(work.queue.time,"time",lambda:NOW)
    submit(tmp_path,resources.DIRECTION)
    submit(tmp_path)
    assert work.claim_android(tmp_path,"owner","basic",cap.basic())["kind"]==work.KIND
    assert not work.claim_android(tmp_path,"owner","basic2",cap.basic())
    assert not work.claim_android(tmp_path,"owner","slow",cap.normalize(profile(18)))
    task=work.claim_android(tmp_path,"owner","new",cap.normalize(profile(60)))
    assert task["kind"]==resources.DIRECTION
    assert set(task["payload"])=={"prompt"} and "WAIT" not in task["payload"]["prompt"]
    assert "public" in task["kind"] and task["expires"]<=NOW+90


def test_no_worker_required(monkeypatch,tmp_path):
    monkeypatch.setattr(work.queue.time,"time",lambda:NOW)
    submit(tmp_path)
    monkeypatch.setattr(work.queue.time,"time",lambda:NOW+work.HANDOFF)
    assert work.complete_on_hp(tmp_path)
    assert not work.complete_on_hp(tmp_path)


def test_idle_hp_can_recover_short_summary(monkeypatch,tmp_path):
    monkeypatch.setattr(work.queue.time,"time",lambda:NOW)
    with closing(work.queue.connect(tmp_path)) as db,db:
        work.queue.enqueue(db,work.POOL,work.KIND,dict(returns_bp=[1,-4,5]),ttl=180)
    task=work.claim_android(tmp_path,"o","new",cap.normalize(profile(60)))
    assert task["expires"] == NOW + work.LEASE
    monkeypatch.setattr(work.queue.time,"time",lambda:NOW+work.HANDOFF)
    recovered=work.queue.claim(tmp_path,work.POOL,"hp",[work.KIND],min_age=work.HANDOFF)
    assert recovered["id"] == task["id"] and recovered["token"] != task["token"]

def test_real_transport_keeps_orders_off_pool(tmp_path,monkeypatch):
    import secrets
    from werkzeug.test import Client
    from backend.identity import Accounts, Settings
    from backend.server import Application
    from agents.registry import Registry
    from paper_trading.v2_engine import Engine
    from learning.qwen_rules import record_decision
    monkeypatch.setattr(work.queue.time,"time",lambda:NOW)
    settings=Settings("http://localhost")
    with closing(Registry(tmp_path/"agents.sqlite3",quantum_profile="local_research")) as roles:
        engine=Engine(tmp_path,roles,clock=lambda:NOW)
        client=Client(Application(settings,Accounts(tmp_path/"account.sqlite3",settings),engine,roles))
        headers={"Origin":settings.origin}
        assert client.post("/api/register",headers=headers,json={
            "email":"pool@example.test","password":secrets.token_urlsafe(32)}).status_code==200
        def ask(action,**extra):
            return client.post("/api/qwen",headers=headers,json=dict(action=action,device_id="p",**extra))
        record_decision(tmp_path,"owner-order",dict(at=NOW,market="private",side="sell",
                        action="pending",evidence=dict(expires=NOW+40,route="extended")))
        submit(tmp_path)
        assert ask("peer_task").json=={"task":None}
        response=ask("peer_task_general",capacity=profile(55))
        assert response.status_code==200 and response.json["task"] is None
        job=response.json["general"]
        assert job["kind"]==work.KIND and "private" not in json.dumps(job)
        assert ask("peer_vote",opinion="WAIT",task_id="1",token="f"*64).status_code==409
        assert ask("general_result",task_id=job["id"],token=job["token"],
                   result=work.summarize(job["payload"]["returns_bp"])).json=={"accepted":True}
        with closing(sqlite3.connect(tmp_path/"qwen-final.sqlite3")) as db:
            assert db.execute("select count(*) from decision_history").fetchone()==(1,)
            assert not db.execute("select 1 from sqlite_master where name='peer_leases'").fetchone()
