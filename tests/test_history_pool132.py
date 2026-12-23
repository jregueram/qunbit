from contextlib import closing
import json
import time
from unittest.mock import patch
from backend import cooperative_compute as coop, history_pool132 as h
from engines.inference import compute_queue as q
from backend.identity import Denied
import pytest

def make(now):
    t=int(now//300)*300
    return [(t-i*300,100+i*.2,t) for i in reversed(range(142))]

def test_old_clients_cannot_take_history_and_no_private_payload(tmp_path):
    now=time.time()
    for _ in range(2):
        h.offer(tmp_path,dict(venue="gate",market_key="gate:P_USDT",wallet="secret"),make(now),now)
    h.drain(tmp_path,coop.POOL,now)
    with closing(q.connect(tmp_path)) as db,db:
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]==1
        db.execute("UPDATE jobs SET created=created-12")
    assert coop.claim_public(tmp_path,"volunteer",{},android=False) is None
    assert coop.claim_public(tmp_path,"old",{},android=True) is None
    job=coop.claim_public(tmp_path,"android",dict(history_v1=True),android=True)
    assert job["kind"]==h.KIND and set(job["payload"])=={"returns_bp"}
    assert not coop.claim_public(tmp_path,"second",dict(history_v1=True),android=True)
    submit=lambda r:coop.complete_public(tmp_path,"android",job["id"],job["token"],r)
    for bad in ([True],[0,2],[999],[],[-1],[1,"abc"]):
        with pytest.raises(Denied):submit({"starts":bad})
    result=dict(starts=h.nearest(job["payload"]["returns_bp"]))
    assert submit(result)["accepted"]
    # A missing HTTP ACK must allow a retry with exactly the same proof.
    assert submit(result)["accepted"]
    with pytest.raises(Denied):submit(dict(starts=[10000]))
    with closing(q.connect(tmp_path)) as db:
        assert db.execute("SELECT COUNT(*) FROM jobs WHERE state='completed'").fetchone()[0]==1
    final=h.latest(tmp_path)
    assert final["research_only"] and set(final["historical_bp"])=={"5","15","30"}
    assert final["gross_before_costs"]

def test_stale_future_gaps_and_private_data_rejected(tmp_path):
    now=time.time()
    b=make(now)
    for key in ["alpaca_iex:A","ibkr_demo:B","account:C","gate:PAYLOAD?"]:
        h.offer(tmp_path,dict(market_key=key,venue=key.split(":")[0]),b,now)
    h.drain(tmp_path,coop.POOL,now)
    assert not (tmp_path/q.FILE).exists()
    assert h.payload("gate:K",b,now+600) is None
    assert h.payload("gate:K",b[:12]+b[13:],now) is None
    b[-1]=(b[-1][0],5,now+1)
    assert h.payload("gate:K",b,now) is None

def test_time_separation_and_deterministic_ties():
    for length in (32,33,48,70,122,141):
        r=[0]*length
        p={"returns_bp":r}
        starts=h.nearest(r)
        assert starts==list(range(0,length-18,13))[:5]
        assert h.valid(p,{"starts":starts})
        assert all(i+13<=length-6 for i in starts)
    with patch.object(h,"audited",return_value=True):
        assert not h.valid(p,{"starts":[1,14,27,40,53]})

def test_desktop_worker_accepts_absolute_engine_spool_only_for_its_root(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    from pathlib import Path
    root=Path("data/qunbit-v02")
    root.mkdir(parents=True)
    now=time.time()
    h.offer(root.resolve(),dict(venue="gate",market_key="gate:P_USDT"),make(now),now)
    h.drain(tmp_path,coop.POOL,now)
    assert not (tmp_path/q.FILE).exists()
    h.drain(root,coop.POOL,now)
    with closing(q.connect(root)) as db:
        assert db.execute("SELECT COUNT(*) FROM jobs WHERE kind=?",(h.KIND,)).fetchone()[0]==1

def test_background_only_faster_clients_first(tmp_path):
    now=time.time()
    h.offer(tmp_path,dict(venue="kraken",market_key="kraken:XUSD"),make(now),now)
    h.drain(tmp_path,coop.POOL,now)
    p=dict(history_v1=True)
    assert not coop.claim_public(tmp_path,"slow",p,android=True)
    p["telemetry"]=dict(sample_input_tokens=90,sample_elapsed_ms=900,sample_at=now)
    assert coop.claim_public(tmp_path,"quick",p,android=True)
    coop.revoke_public(tmp_path,"quick")
    assert coop.claim_public(tmp_path,"next",p,android=True)
