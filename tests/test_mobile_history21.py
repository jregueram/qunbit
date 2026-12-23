from contextlib import closing
import json
import sqlite3
import time

import pytest

from backend import android_versions, cluster_compute, compute_lab, compute_orchestrator
from backend import cooperative_compute as coop, history_pool132 as history
from backend import mobile_history21 as mobile, research_pool
from engines.inference import compute_queue as queue
from scripts import risk_kernel


def enqueue(root, instrument="gate:TEST_USDT", device="mobile_one", n=120, age=5):
    p = dict(instrument=instrument, returns_bp=[(17*i)%37-12 for i in range(n)],
             end=int(time.time())-age)
    key = queue.submit(root, coop.POOL, history.KIND, p, ttl=150)
    worker = coop.android_id("owner", device) if device else "hp"
    job = queue.claim(root, coop.POOL, worker, [history.KIND], lease=12)
    assert job["id"] == key
    answer = research_pool.history_result(p["returns_bp"])
    if device:
        answer.pop("moments")
    assert coop.complete_public(root, worker, key, job["token"], answer)["accepted"]
    return key, worker, p


def jobs(root, kind):
    with closing(queue.connect(root)) as db:
        return db.execute("SELECT * FROM jobs WHERE kind=? ORDER BY created", (kind,)).fetchall()


@pytest.mark.parametrize("market,scope", [("gate:TEST_USDT","USDT"), ("kraken:XUSD","USD")])
def test_real_completed_mobile_is_rechecked_consumed_once_and_linked(tmp_path, market, scope):
    key, worker, p = enqueue(tmp_path,market)
    now = time.time()
    before = jobs(tmp_path,history.KIND)[0]
    assert mobile.consume(tmp_path,before["finished"]-.001)==0
    assert mobile.consume(tmp_path,now)==1
    assert mobile.consume(tmp_path,now+1)==0
    assert dict(before) == dict(jobs(tmp_path,history.KIND)[0])
    assert list(json.loads(before["result"]))==["starts"]
    derived, = jobs(tmp_path,risk_kernel.KIND)
    assert derived["id"]==compute_orchestrator.digest([risk_kernel.KIND,key])[:32]
    assert json.loads(derived["payload"])==dict(task="regime",rows=p["returns_bp"])
    assert derived["owner"]==coop.POOL and derived["state"]=="queued"
    with cluster_compute.registry(tmp_path) as db:
        assert tuple(db.execute("SELECT parent,scope FROM derived").fetchone())==(key,scope)
        assert not db.execute("SELECT 1 FROM receipts").fetchone()
        assert not db.execute("SELECT 1 FROM used").fetchone()
    with closing(queue.connect(tmp_path)) as db:
        r=db.execute("SELECT * FROM mobile_history21").fetchone()
        assert r["proof"]==compute_orchestrator.proof(before)
        f=json.loads(r["feature"])
        assert f["starts"]=="Android" and f["moments"]=="ZBook"
        assert f["authority"] is False and f["gross_before_costs"] is True
        expected=compute_lab.transform(history.KIND,p,research_pool.history_result(p["returns_bp"]))
        assert expected.items() <= f.items()
    a=mobile.panel(tmp_path,now+1)
    assert a["consumed_5m"]==a["derived_5m"]==1
    assert a["authority"] is False and worker not in json.dumps(a)
    assert mobile.panel(tmp_path,now-1)["consumed_5m"]==0
    assert mobile.panel(tmp_path,now+301)["consumed_5m"]==0
    assert mobile.panel(tmp_path,now+301)["consumed_24h"]==1
    assert mobile.panel(tmp_path,now+86401)["consumed_24h"]==0


def test_relink_after_interrupted_child_submission(tmp_path,monkeypatch):
    key,_,p=enqueue(tmp_path)
    send=compute_lab.anonymous
    def interrupted(*args):
        send(*args)
        raise sqlite3.OperationalError("interrupted")
    with monkeypatch.context() as m:
        m.setattr(compute_lab,"anonymous",interrupted)
        with pytest.raises(sqlite3.OperationalError):
            mobile.consume(tmp_path,time.time())
    assert mobile.panel(tmp_path)["consumed_5m"]==0
    assert mobile.consume(tmp_path,time.time())==1
    assert len(jobs(tmp_path,risk_kernel.KIND))==1
    with cluster_compute.registry(tmp_path) as db:
        assert db.execute("SELECT parent FROM derived").fetchall()[0][0]==key
    # Never reattribute an existing receipt after the worker identity changes.
    with closing(queue.connect(tmp_path)) as db,db:
        db.execute("UPDATE jobs SET worker='retired-volunteer' WHERE id=?",(key,))
    assert not mobile.panel(tmp_path)["devices"]


def test_local_full_result_never_inflates_mobile_totals(tmp_path):
    local,_,_=enqueue(tmp_path,device=None)
    assert mobile.consume(tmp_path,time.time())==0
    stat=mobile.panel(tmp_path)
    assert stat["consumed_5m"]==0 and not stat["devices"] and stat["last_at"] is None
    assert stat["local"]["consumed_5m"]==stat["local"]["derived_5m"]==1
    enqueue(tmp_path,device="mobile_one",n=60)
    enqueue(tmp_path,device="mobile_two")
    for device,name in (("mobile_one","samsung SM-S942B"),("mobile_two","Private phone name")):
        android_versions.receive(tmp_path,"owner",dict(action="device_version_report",
            device_id=device,device_name=name,package="ch.investai.terminal",versionCode=143,
            versionName="2.0.0-beta.92"),time.time())
    assert mobile.consume(tmp_path,time.time())==2
    stat=mobile.panel(tmp_path)
    assert stat["consumed_5m"]==2 and stat["derived_5m"]==1 and len(stat["devices"])==2
    assert stat["local"]["consumed_5m"]==1
    assert next(i for i in stat["devices"] if i["name"]=="Samsung S26")["derived_5m"]==0
    assert not any(leak in json.dumps(stat) for leak in ["Private","mobile_one","owner",local])


def test_empty_paths_and_unusable_jobs(tmp_path):
    assert mobile.consume(tmp_path,time.time())==0
    assert mobile.panel(tmp_path)["devices"]==[] and not list(tmp_path.iterdir())
    enqueue(tmp_path,age=601)
    enqueue(tmp_path,age=-2)
    enqueue(tmp_path,instrument="kraken:XEUR")
    late,_,_=enqueue(tmp_path)
    wrong,_,_=enqueue(tmp_path)
    corrupt,_,_=enqueue(tmp_path,device=None)
    with closing(queue.connect(tmp_path)) as db,db:
        db.execute("UPDATE jobs SET lease_until=finished WHERE id=?",(late,))
        db.execute("UPDATE jobs SET result=? WHERE id=?",(json.dumps({"starts":[True]}),wrong))
        db.execute("UPDATE jobs SET result=json_set(result,'$.moments[1][1]',0) WHERE id=?",(corrupt,))
    assert mobile.consume(tmp_path,time.time())==0
    assert not jobs(tmp_path,risk_kernel.KIND)
    assert not mobile.panel(tmp_path)["devices"]
    assert mobile.panel(tmp_path)["local"]["consumed_24h"]==0


def test_recompute_provisional_starts_before_use(tmp_path,monkeypatch):
    monkeypatch.setattr(history,"audited",lambda p:False)
    p=dict(instrument="gate:K_USDT",returns_bp=[0]*120,end=int(time.time()))
    key=queue.submit(tmp_path,coop.POOL,history.KIND,p,ttl=150)
    worker=coop.android_id("owner","mobile_one")
    job=queue.claim(tmp_path,coop.POOL,worker,[history.KIND],lease=12)
    # Recreate a legacy provisional completion accepted before the current strict ingress.
    assert queue.complete(tmp_path,coop.POOL,worker,key,job["token"],{"starts":[1,14,27,40,53]},
                          validate=lambda kind,payload,result: history.valid(payload,result))
    assert mobile.consume(tmp_path,time.time())==0
    assert not jobs(tmp_path,risk_kernel.KIND)
    assert not mobile.panel(tmp_path)["devices"]
