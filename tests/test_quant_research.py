"""Quantitative research protocol, source isolation and ranking receipts."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import cluster_compute as cluster, cooperative_compute as public, quant_research as q
from backend import quant_context as context
from engines.inference import compute_queue as queue
from scripts import quant_kernel as k
from scripts.cluster_node import solve

def payload(family="trend"):
    # Synthetic test only, not a market result.
    closes=[1000000+i*300+(i%19-9)*2000 for i in range(680)]
    return dict(version=k.VERSION,family=family,o=closes[:],c=closes,digest=k.digest(closes,closes))

class Quant(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
    def test_train_does_not_use_future(self):
        p=payload()
        before=k.selected(p)
        p["o"][441:]=[v*2 for v in p["o"][441:]]
        p["c"][441:]=[v*2 for v in p["c"][441:]]
        p["digest"]=k.digest(p["o"],p["c"])
        self.assertEqual(k.selected(p),before)
    def test_kernel_replay_and_invalid_receipt(self):
        p=payload("momentum")
        r=k.solve(p)
        self.assertTrue(k.verify(p,r,full=True))
        r["metrics"][2][1][0]+=1
        self.assertFalse(k.verify(p,r))
    def test_owner_dedicated_only_and_real_receipt(self):
        import secrets
        p=payload()
        jid=queue.submit(self.root,public.POOL,k.KIND,p)
        def enroll(profile):
            grant=cluster.pair(self.root,profile)
            key=secrets.token_hex(32)
            cluster.enroll(self.root,dict(code=grant["code"],credential=key,label=profile))
            return key
        cap=dict(threads=4,free_mib=24000,temp_c=30,plugged=True,battery_pct=100,cpu_pct=10,quant_grid_v1=True)
        mobile=enroll("mobile")
        self.assertEqual(cluster.work(self.root,"claim",dict(credential=mobile,capacity=cap))["jobs"],[])
        old=enroll("dedicated")
        self.assertEqual(cluster.work(self.root,"claim",dict(credential=old,capacity=dict(cap,quant_grid_v1=False)))["jobs"],[])
        elite=enroll("dedicated")
        job=cluster.work(self.root,"claim",dict(credential=elite,capacity=cap))["jobs"][0]
        self.assertEqual(job["id"],jid)
        result=solve(job)
        self.assertTrue(cluster.work(self.root,"complete",dict(credential=elite,results=[result]))["receipts"][0]["accepted"])
        self.assertTrue(cluster.work(self.root,"complete",dict(credential=elite,results=[result]))["receipts"][0]["accepted"])
    def test_context_cutoff_and_neutral_rejection(self):
        now=time.time()
        record=dict(symbol="XBT",minutes=240,family="trend",worker="auxiliary",finished=now-3,end=now-10,
                    qualified=False,selection_verified=True,latest_long=True,job_id="a"*32,
                    result_sha256="b"*64,dataset_sha256="c"*64,params=[5,40,0])
        row=dict(venue="kraken",quote="USD",base="BTC")
        context.publish(self.root,dict(studies=[record]),now)
        r=context.consult(self.root,row,now)
        self.assertEqual(r["exploration_factor"],1)
        self.assertFalse(r["order_authority"])
        context.publish(self.root,dict(studies=[dict(record,qualified=True)]),now)
        self.assertEqual(context.consult(self.root,row,now)["exploration_factor"],1.1)
        self.assertIsNone(context.consult(self.root,row,now+91))
        cross=context.consult(self.root,dict(row,quote="USDT"),now)
        self.assertEqual(cross["exploration_factor"],1)
        self.assertFalse(cross["exact_market_scope"])
        self.assertIsNone(context.consult(self.root,dict(row,venue="mexc"),now))
    def test_fallback_without_node(self):
        p=payload()
        with patch.object(queue.time,"time",return_value=100000):
            jid=queue.submit(self.root,public.POOL,k.KIND,p,ttl=3600)
        with patch.object(queue.time,"time",return_value=100200):
            self.assertTrue(q.cover(self.root,100200))
        from contextlib import closing
        with closing(queue.connect(self.root)) as db:
            self.assertEqual(db.execute("SELECT worker FROM jobs WHERE id=?",(jid,)).fetchone()[0],q.LOCAL_WORKER)
