"""Bounded local research recovery. Only temporary journals and synthetic time."""
from contextlib import closing

import pytest
from backend import compute_lab as lab,cluster_compute as cluster
from engines.inference import compute_queue as queue
from scripts import risk_kernel as risk


@pytest.fixture
def clock(monkeypatch):
    stamp=[1800000000.]
    monkeypatch.setattr(lab.time,"time",lambda:stamp[0])
    return stamp


def issue(root,n=1):
    p=dict(task="regime",rows=list(range(96)))
    return [queue.submit(root,lab.public.POOL,risk.KIND,p,ttl=300) for _ in range(n)]


def local_count(root):
    with cluster.registry(root) as db:
        return db.execute("SELECT count(*) FROM used WHERE node='local'").fetchone()[0]


@pytest.mark.parametrize("profile,state,slots,age,fast",[
    ("dedicated","active",4,25,False),
    ("dedicated","active",4,25.01,True),
    ("dedicated","active",0,0,True),
    ("dedicated","paused",4,0,True),
    ("balanced","active",4,0,True),
])
def test_worker_age_and_readiness(tmp_path,clock,profile,state,slots,age,fast):
    issue(tmp_path)
    clock[0]+=12
    with cluster.registry(tmp_path) as db:
        db.execute("""INSERT INTO nodes(id,credential,label,profile,state,slots,seen)
            VALUES('n','test','lab',?,?,?,?)""",(profile,state,slots,clock[0]-age))
    lab.fallback(tmp_path,clock[0])
    assert local_count(tmp_path)==int(fast)
    clock[0]+=33
    with cluster.registry(tmp_path) as db:
        db.execute("UPDATE nodes SET seen=?",(clock[0],))
    lab.fallback(tmp_path,clock[0])
    assert local_count(tmp_path)==1


def test_offline_threshold_and_batch_limit(tmp_path,clock):
    issue(tmp_path,12)
    clock[0]+=11.9
    lab.fallback(tmp_path,clock[0])
    assert local_count(tmp_path)==0
    clock[0]+=.1
    lab.fallback(tmp_path,clock[0])
    assert local_count(tmp_path)==10
    lab.fallback(tmp_path,clock[0])
    assert local_count(tmp_path)==12


def test_two_second_budget_prevents_another_claim(tmp_path,clock,monkeypatch):
    issue(tmp_path,4)
    clock[0]+=20
    elapsed=[0.]
    monkeypatch.setattr(lab.time,"monotonic",lambda:elapsed[0])
    original=lab.transform
    def work(*args):
        elapsed[0]+=1.
        return original(*args)
    monkeypatch.setattr(lab,"transform",work)
    lab.fallback(tmp_path,clock[0])
    assert local_count(tmp_path)==2


def test_expired_worker_does_not_lose_an_active_lease(tmp_path,clock):
    issue(tmp_path)
    task=queue.claim(tmp_path,lab.public.POOL,"remote",[risk.KIND],lease=30)
    clock[0]+=26
    lab.fallback(tmp_path,clock[0])
    assert local_count(tmp_path)==0
    clock[0]+=4
    lab.fallback(tmp_path,clock[0])
    assert local_count(tmp_path)==1
    assert not queue.complete(tmp_path,lab.public.POOL,"remote",task["id"],task["token"],
                              risk.solve(task["payload"]),validate=risk.valid)


@pytest.mark.parametrize("remote",[True,False])
def test_consumption_is_timestamped_after_transformation(tmp_path,clock,monkeypatch,remote):
    issue(tmp_path)
    clock[0]+=20
    if remote:
        task=queue.claim(tmp_path,lab.public.POOL,"remote",[risk.KIND],lease=30)
        answer=risk.solve(task["payload"])
        assert queue.complete(tmp_path,lab.public.POOL,"remote",task["id"],task["token"],
                              answer,validate=risk.valid)
        with cluster.registry(tmp_path) as db:
            lab.o.accept(db,tmp_path,"remote","remote",dict(id=task["id"],result=answer))
    original=lab.transform
    def work(*args):
        clock[0]+=1.25
        return original(*args)
    monkeypatch.setattr(lab,"transform",work)
    cutoff=clock[0]
    if remote:
        assert lab.consume(tmp_path,cutoff)==1
        assert lab.consume(tmp_path,clock[0])==0
    else:
        lab.fallback(tmp_path,cutoff)
    with cluster.registry(tmp_path) as db:
        at=db.execute("SELECT at FROM used").fetchone()[0]
    with closing(queue.connect(tmp_path)) as db:
        finished=db.execute("SELECT finished FROM jobs").fetchone()[0]
    assert finished==cutoff and at==cutoff+1.25


def test_mobile_consumer_scheduled_every_three_seconds(tmp_path,clock,monkeypatch):
    from backend import mobile_history21
    worker=lab.Worker(tmp_path)
    seen=[]
    def skip(*args):
        pass
    def step(seconds):
        clock[0]+=seconds
        if clock[0]>=1800000007:
            worker.stop_event.set()
    monkeypatch.setattr(worker.stop_event,"wait",step)
    monkeypatch.setattr(mobile_history21,"consume",lambda root,now:seen.append((root,now)))
    monkeypatch.setattr(lab.o,"validate_backlog",skip)
    monkeypatch.setattr(worker,"new_pairs",skip)
    for name in ("consume","fallback","specialist_expiry","physical_shadow","panel"):
        monkeypatch.setattr(lab,name,skip)
    worker.run()
    assert seen==[(tmp_path,1800000000+i) for i in (0,3,6)]


def test_panel_survives_absent_selection_monitor(tmp_path,clock,monkeypatch):
    import sys
    from types import SimpleNamespace
    for name,method in [("learning.observer19","panel"),("learning.paired15","report"),
                        ("learning.netprob_study","report"),("agents.model_router_v2","status"),
                        ("backend.compute_metrics","panel"),("backend.mobile_history21","panel")]:
        monkeypatch.setitem(sys.modules,name,SimpleNamespace(**{method:lambda root:{"seen":True}}))
    monkeypatch.setitem(sys.modules,"learning.watcher21",None)
    lab.panel(tmp_path,clock[0])
    status=lab.read_panel(tmp_path,clock[0])
    assert status["mobile21"]=={"seen":True}
    assert "unavailable" in status["selection21"]
    monkeypatch.setitem(sys.modules,"learning.watcher21",SimpleNamespace(panel=lambda root:{"selected":False}))
    lab.panel(tmp_path,clock[0])
    assert lab.read_panel(tmp_path,clock[0])["selection21"]=={"selected":False}
