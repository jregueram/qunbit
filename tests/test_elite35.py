"""Exercise the actual authorized v2 client and queues on a temporary root."""
from contextlib import closing
import json
import secrets
import time
from unittest.mock import patch

import pytest

from backend import cluster_compute as cc, compute_lab as lab, compute_orchestrator as orch
from backend import cooperative_compute as public, grid_stability35 as study, quant_research as qr
from engines.inference import compute_queue as queue
from scripts import cluster_node as client, quant_kernel as grid


CAP=dict(protocol=2,quant_grid_v1=True,risk_lab_v1=True,threads=4,free_mib=20000,
         refill_v1=True,interactive=False,os="Linux",physical=2,ram_mib=32000,
         battery_pct=90,plugged=False,temp_c=42,cpu_pct=17,rtt_ms=80,last_batch_ms=550)


@pytest.mark.parametrize("changes,eligible",[
    ({},True),({"cpu_pct":69,"battery_pct":11,"temp_c":69},True),
    ({"interactive":True},False),({"battery_pct":10},False),({"temp_c":70},False),
    ({"temp_c":None},False),({"cpu_pct":70},False),({"cpu_pct":None},False),
    ({"last_batch_ms":12000},False),({"battery_pct":None},False),({"rtt_ms":1500},False),
    ({"rtt_ms":None},False),({"refill_v1":False},False),({"plugged":None},False)])
def test_power_limits(changes,eligible):
    m=dict(CAP,**changes)
    assert [orch.route("dedicated",m,k,4)["quant_grid_v1"] for k in range(4)]==[eligible]*4
    assert not orch.route("balanced",m,0,4)["quant_grid_v1"]
    assert not orch.route("mobile",m,0,4)["quant_grid_v1"]


def enroll(root):
    key=secrets.token_hex(32)
    n=cc.enroll(root,dict(code=cc.pair(root,"dedicated")["code"],credential=key,label="test"))
    return key,n["id"]


def public_data(root):
    d=root/"strategy-study"
    d.mkdir()
    now=int(time.time())
    end=now//14400*14400
    bars=[[end+(i-719)*14400,100+i%7,105,97,100+i%5] for i in range(719)]
    (d/"XBT-240.json").write_text(json.dumps(dict(rows=bars,observed=now,sha256="0"*64,
        url="https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=240")))


def test_v2_all_lanes_consume_and_independent_study(tmp_path):
    public_data(tmp_path)
    key,_=enroll(tmp_path)
    assert qr.offer(tmp_path)==4
    assert qr.offer(tmp_path)==0
    claim=dict(credential=key,capacity=CAP)
    with pytest.raises(cc.Denied):cc.work(tmp_path,"claim",dict(claim,credential="bad"))
    reply=cc.work(tmp_path,"claim",claim)
    assert qr.online_dedicated(tmp_path,time.time())
    assert not qr.cover(tmp_path,time.time())
    for n,temperature in [(719,45),(672,85)]:
        tasks=reply["jobs"]
        assert [t["slot"] for t in tasks]==[0,1,2,3]
        assert all(t["kind"]==grid.KIND and len(t["payload"]["o"])==n for t in tasks)
        assert {t["payload"]["family"] for t in tasks}==set(grid.FAMILIES)
        ack=cc.work(tmp_path,"complete",dict(claim,results=list(map(client.solve,tasks)),
                                               capacity=dict(CAP,temp_c=temperature)))
        assert all(x["accepted"] for x in ack["receipts"])
        reply=ack["next"]
    assert not reply["slots"] and not reply["jobs"]
    assert study.update(tmp_path,time.time())["checked"]==0
    assert lab.consume(tmp_path,time.time())==8
    snap=study.update(tmp_path,time.time())
    assert snap["checked"]==snap["remote_short"]==snap["latest"]==4
    assert snap["authority"] is False
    assert study.update(tmp_path,time.time())==snap
    assert len(qr.snapshot(tmp_path)["studies"])==4
    assert not (tmp_path/"paper_v2.sqlite3").exists()


def test_disconnect_and_late_result(tmp_path):
    public_data(tmp_path)
    key,_=enroll(tmp_path)
    qr.offer(tmp_path)
    ack=cc.work(tmp_path,"claim",dict(credential=key,capacity=CAP))
    abandoned={j["id"]:j for j in ack["jobs"]}
    at=time.time()+200
    with patch.object(queue.time,"time",return_value=at):
        assert not qr.online_dedicated(tmp_path,at)
        assert qr.cover(tmp_path,at)
        with closing(queue.connect(tmp_path)) as q:
            jid=q.execute("SELECT id FROM jobs WHERE worker=?",(qr.LOCAL_WORKER,)).fetchone()[0]
        late=cc.work(tmp_path,"complete",dict(credential=key,results=[client.solve(abandoned[jid])]))
        assert not late["receipts"][0]["accepted"]
        assert not (tmp_path/"paper_v2.sqlite3").exists()


def test_online_but_starving(tmp_path):
    public_data(tmp_path)
    key,_=enroll(tmp_path)
    qr.offer(tmp_path)
    future=time.time()+400
    with patch.object(queue.time,"time",return_value=future):
        cc.work(tmp_path,"claim",dict(credential=key,capacity=CAP))
        assert qr.online_dedicated(tmp_path,future)
        assert qr.cover(tmp_path,future)


def test_compare_tamper(tmp_path):
    public_data(tmp_path)
    op,cl,meta=qr.dataset(tmp_path,"XBT",240,time.time())
    p=dict(version=1,family="trend",o=op,c=cl,digest=meta["digest"])
    v=study.shorten(p)
    assert len(v["c"])==672 and study.shorten(v) is None
    a,b=grid.solve(p),grid.solve(v)
    assert not study.compare(p,a,v,b)["authority"]
    b["metrics"][2][1][0]+=1
    with pytest.raises(ValueError):study.compare(p,a,v,b)
