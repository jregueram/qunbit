"""Public-only APK 143 pull scheduling, simulated devices and temporary DBs."""
from contextlib import closing
from unittest.mock import patch
import pytest

from backend import cooperative_compute as coop, mobile_capacity as cap
from backend import history_pool132 as history, pool_resources as resources
from backend.identity import Denied
from engines.inference import compute_queue as q


MOBILE = dict(cap.basic(),history_v1=True)
DEDICATED = dict(research_v1=True,dedicated_fast=True,risk_lab_v1=True,
                 capacity_mib=1024,transfer_limit=16000)


def pull(root,name,profile=MOBILE):
    return coop.claim_android(root,"owner",name,profile)


def elite(root,slot):
    return coop.claim_public(root,f"volunteer-dedicated-test-{slot}",DEDICATED)


def enqueue(root,kind=history.KIND,n=1,ttl=150):
    with closing(q.connect(root)) as db,db:
        for _ in range(n):
            values=[0]*120 if kind==history.KIND else [4,-2,9]
            q.enqueue(db,coop.POOL,kind,dict(instrument="BTC",returns_bp=values),ttl=ttl)


def test_coexisting_pools_three_empty_mobile_pulls_then_four_dedicated(tmp_path):
    # APK 143 performs this numerical kernel even with no LLM installed.
    for name in ("a","b","c"):
        assert not pull(tmp_path,name)
    enqueue(tmp_path,n=7)
    distributed=[elite(tmp_path,i) for i in range(4)]
    assert all(j and j["kind"]==history.KIND for j in distributed)
    assert not elite(tmp_path,4)
    for name in ("c","b","a"):
        j=pull(tmp_path,name)
        assert j["kind"]==history.KIND and set(j["payload"])=={"returns_bp"}
        distributed.append(j)
        worker=coop.android_id("owner",name)
        assert coop.complete_public(tmp_path,worker,j["id"],j["token"],
                                   dict(starts=history.nearest(j["payload"]["returns_bp"])))["accepted"]
    assert len({j["id"] for j in distributed})==7
    enqueue(tmp_path)
    assert elite(tmp_path,5) # preferences end on grants


def test_fast_poller_does_not_take_the_only_job(tmp_path):
    assert not pull(tmp_path,"a")
    assert not pull(tmp_path,"b")
    enqueue(tmp_path)
    assert not pull(tmp_path,"b")
    assert pull(tmp_path,"a")
    enqueue(tmp_path)
    assert pull(tmp_path,"b")


def test_cap_reservations_even_after_many_joins(tmp_path):
    for i in range(8):
        assert not pull(tmp_path,str(i))
    enqueue(tmp_path,n=4)
    assert elite(tmp_path,0)
    assert not elite(tmp_path,1)


def test_bound_delays_and_preserve_local_handoff(tmp_path,monkeypatch):
    now=1800000000
    monkeypatch.setattr(q.time,"time",lambda:now)
    assert not pull(tmp_path,"phone")
    enqueue(tmp_path,coop.KIND)
    assert not elite(tmp_path,0)
    now+=coop.HANDOFF-coop.LEASE
    assert elite(tmp_path,0)["kind"]==coop.KIND
    enqueue(tmp_path)
    assert not elite(tmp_path,1)
    now+=11
    assert elite(tmp_path,1)["kind"]==history.KIND
    assert not pull(tmp_path,"phone")
    enqueue(tmp_path,coop.KIND)
    now+=coop.HANDOFF
    assert not pull(tmp_path,"phone")
    assert coop.complete_on_hp(tmp_path)


def test_expiry_and_revocation_clear_turn(tmp_path,monkeypatch):
    now=1800000000
    monkeypatch.setattr(q.time,"time",lambda:now)
    assert not pull(tmp_path,"phone")
    enqueue(tmp_path,ttl=10)
    assert elite(tmp_path,0)
    now+=15
    enqueue(tmp_path)
    assert elite(tmp_path,1)
    assert not pull(tmp_path,"phone")
    coop.revoke_public(tmp_path,coop.android_id("owner","phone"))
    enqueue(tmp_path)
    assert elite(tmp_path,2)


def test_llm_slowdown_does_not_apply_to_integers_or_allow_unfit_models(tmp_path,monkeypatch):
    now=1800000000
    monkeypatch.setattr(q.time,"time",lambda:now)
    assert not pull(tmp_path,"phone")
    enqueue(tmp_path,resources.DIRECTION)
    enqueue(tmp_path)
    profile=dict(MOBILE,input_token_budget=1976,max_prompt_bytes=1816,
                 telemetry=dict(concurrency=1,sample_at=now,sample_input_tokens=100,sample_elapsed_ms=8000))
    assert pull(tmp_path,"phone",profile)["kind"]==history.KIND
    profile["telemetry"]["sample_elapsed_ms"]=500
    assert pull(tmp_path,"fast",profile)["kind"]==resources.DIRECTION


def test_mobile_proof_cannot_be_only_plausible(tmp_path):
    enqueue(tmp_path)
    j=pull(tmp_path,"phone")
    worker=coop.android_id("owner","phone")
    with patch.object(history,"audited",return_value=False):
        candidate=dict(starts=[1,14,27,40,53])
        assert history.valid(j["payload"],candidate)
        with pytest.raises(Denied):
            coop.complete_public(tmp_path,worker,j["id"],j["token"],candidate)
        assert coop.complete_public(tmp_path,worker,j["id"],j["token"],
                                    dict(starts=[0,13,26,39,52]))["accepted"]


def test_inactive_mobile_and_local_scope(tmp_path):
    other=tmp_path/"elsewhere"
    other.mkdir()
    assert not pull(other,"elsewhere")
    enqueue(tmp_path)
    assert not pull(tmp_path,"paused",dict(MOBILE,telemetry={"concurrency":0}))
    assert not pull(tmp_path,"stale",dict(MOBILE,fresh=False))
    assert elite(tmp_path,1)


def test_unclaimed_mobile_preference_does_not_block_lab(tmp_path):
    from scripts.risk_kernel import KIND
    assert not pull(tmp_path,"phone")
    enqueue(tmp_path)
    q.submit(tmp_path,coop.POOL,KIND,dict(task="regime",rows=list(range(96))))
    assert elite(tmp_path,0)["kind"]==KIND
    assert pull(tmp_path,"phone")["kind"]==history.KIND


def test_apk143_http_pull_scoped_and_research_only(tmp_path):
    import secrets
    import time
    from werkzeug.test import Client
    from agents.registry import Registry
    from backend.identity import Accounts,Settings
    from backend.server import Application
    from paper_trading.v2_engine import Engine

    settings=Settings("http://localhost")
    with closing(Registry(tmp_path/"agents.sqlite3",quantum_profile="local_research")) as roles:
        accounts=Accounts(tmp_path/"identity.sqlite3",settings)
        app=Application(settings,accounts,Engine(tmp_path,roles),roles)
        client=Client(app)
        headers={"Origin":settings.origin}
        def post(device,action,**body):
            return client.post("/api/qwen",headers=headers,json=dict(action=action,device_id=device,**body))
        capacity={k:v for k,v in cap.basic().items() if k in cap.FIELDS}
        request=dict(device_name="test",history_v1=True,capacity=capacity)
        assert post("phone","peer_task_general",**request).status_code==401
        assert client.post("/api/register",headers=headers,json={
            "email":"mobile@example.test","password":secrets.token_urlsafe(32)}).status_code==200
        assert post("phone","peer_task_general",**request).json["general"] is None
        q.submit(tmp_path,coop.POOL,history.KIND,dict(instrument="gate:X_USDT",end=int(time.time()),
                 returns_bp=list(range(100))))
        assert not elite(tmp_path,0)
        j=post("phone","peer_task_general",**request).json["general"]
        assert set(j["payload"])=={"returns_bp"}
        answer=dict(task_id=j["id"],token=j["token"],
                    result=dict(starts=history.nearest(j["payload"]["returns_bp"])))
        assert post("other","general_result",**answer).status_code==409
        assert post("phone","general_result",**answer).json=={"accepted":True}
        assert post("phone","general_result",**answer).json=={"accepted":True}
        assert history.latest(tmp_path)["research_only"]

