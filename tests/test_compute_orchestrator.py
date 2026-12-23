from contextlib import closing
import json
import secrets
import tempfile
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from backend import cluster_compute as cc, compute_orchestrator as o, compute_lab as lab
from backend import cooperative_compute as public
from engines.inference import compute_queue as queue
from scripts import risk_kernel as risk
from scripts.cluster_node import solve
from scripts.compute_campaign import metrics


class Hybrid(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root=Path(d.name)
        self.key=secrets.token_hex(32)
        self.nid=cc.enroll(self.root,dict(code=cc.pair(self.root,"dedicated")["code"],credential=self.key,label="lab"))["id"]
        self.cap=dict(protocol=2,threads=4,physical=2,free_mib=2048,ram_mib=4096,plugged=True,temp_c=43,
                      cpu_pct=30,battery_pct=62,quant_grid_v1=True,risk_lab_v1=True,interactive=False,os="Linux")
    def claim(self,**extra):
        return cc.work(self.root,"claim",dict(credential=self.key,capacity=dict(self.cap,**extra)))
    def finish(self,x):
        return cc.work(self.root,"complete",dict(credential=self.key,results=[x]))["receipts"][0]
    def status(self):
        return cc.status(self.root)["nodes"][0]
    def history(self):
        return queue.submit(self.root,public.POOL,public.history.KIND,
            dict(instrument="mexc:TESTUSDT",returns_bp=list(range(120)),end=int(time.time())))
    def test_verified_idempotent_research_no_order(self):
        self.history()
        job=self.claim()["jobs"][0]
        self.assertEqual(set(job["payload"]),{"returns_bp"})
        res=solve(job)
        t=time.time()
        res["usage"]=dict(start=t-.05,end=t,cpu_us=4900,rss_kib=32100,elapsed_us=50000)
        a=self.finish(res)
        self.assertTrue(a["accepted"])
        self.assertEqual(self.finish(res),a)
        self.assertEqual(self.status()["accepted"],1)
        self.assertEqual(self.status()["consumed"],0)
        self.assertEqual(lab.consume(self.root,time.time()),1)
        self.assertEqual(lab.consume(self.root,time.time()),0)
        nxt=self.claim()["jobs"][0]
        self.assertEqual(nxt["kind"],risk.KIND)
        self.assertEqual(set(nxt["payload"]),{"task","rows"})
        self.assertFalse(self.finish(dict(solve(nxt),result={"choice":1}))["accepted"])
        self.assertTrue(self.finish(solve(nxt))["accepted"])
        self.assertEqual(self.status()["rejected"],1)
        lab.consume(self.root,time.time())
        self.assertEqual(self.status()["consumed"],2)
        self.assertEqual(lab.summary(self.root)["features"]["regime"]["samples"],1)
        self.assertFalse((self.root/"paper_v2.sqlite3").exists())
    def test_consume_defers_receipts_newer_than_poll(self):
        self.history()
        job=self.claim()["jobs"][0]
        self.assertTrue(self.finish(solve(job))["accepted"])
        with cc.registry(self.root) as db:
            at=db.execute("SELECT finished FROM receipts").fetchone()[0]
        self.assertEqual(lab.consume(self.root,at-.001),0)
        self.assertEqual(self.status()["consumed"],0)
        self.assertEqual(lab.consume(self.root,at),1)
        self.assertEqual(self.status()["consumed"],1)
    def test_legacy_recovery_only_valid(self):
        self.history()
        j=self.claim()["jobs"][0]
        public.complete_public(self.root,cc.worker_id(self.nid,j["slot"]),j["id"],j["token"],solve(j)["result"])
        self.assertEqual(self.status()["accepted"],0)
        self.assertEqual(o.validate_backlog(self.root),1)
        self.assertEqual(o.validate_backlog(self.root),0)
        self.assertEqual(self.status()["accepted"],1)
        self.assertEqual(self.status()["measured"],0)
        with closing(queue.connect(self.root)) as q,q:q.execute("UPDATE jobs SET result='{}'")
        self.assertEqual(lab.consume(self.root,time.time()),0)
        self.assertEqual(self.status()["consumed"],0)
    def test_tamper_before_backfill(self):
        self.history()
        j=self.claim()["jobs"][0]
        public.complete_public(self.root,cc.worker_id(self.nid,j["slot"]),j["id"],j["token"],solve(j)["result"])
        with closing(queue.connect(self.root)) as q,q:q.execute("UPDATE jobs SET result='{}'")
        o.validate_backlog(self.root)
        self.assertEqual(self.status()["rejected"],1)
        self.assertEqual(self.status()["accepted"],0)
    def test_light_battery_batches(self):
        for changes,slots in [({},4),({"battery_pct":11},4),({"interactive":True},1),
                              ({"temp_c":70},2),({"cpu_pct":50},2),({"threads":2},2)]:
            self.assertEqual(self.claim(**dict({"plugged":False,"battery_pct":78},**changes))["slots"],slots)
    def test_power_and_capacity(self):
        self.assertEqual(self.claim()["slots"],4)
        self.assertEqual(self.claim(interactive=True)["slots"],1)
        self.assertEqual(self.claim(plugged=False)["slots"],4)
        self.assertEqual(self.claim(plugged=False,battery_pct=10)["slots"],0)
        self.assertEqual(self.claim(temp_c=85)["slots"],0)
        self.assertEqual(self.claim(cpu_pct=97)["slots"],0)
        self.assertFalse(o.route("dedicated",dict(self.cap,plugged=False),0,1)["quant_grid_v1"])
        with self.assertRaises(cc.Denied):self.claim(protocol=True)
    def test_remote_valuation_proof(self):
        from scripts.cluster_comparison import paired_proofs
        ts=int(time.time()//900-3)*900
        batch=f"p15b-USD-{ts}-0"
        rows=[[5,6,6,9,0],[0,1,0,0,0]]
        with patch("learning.paired15.chunks",return_value=[(batch,rows)]):
            lab.offer_pairs(self.root,time.time())
            self.assertEqual(paired_proofs(self.root,time.time())["counts"]["without_use"],1)
            job=self.claim()["jobs"][0]
            self.assertTrue(self.finish(solve(job))["accepted"])
            lab.consume(self.root,time.time())
            proof=paired_proofs(self.root,time.time())
            self.assertEqual(proof["remote"]["USD-5"]["delta_micro"],[0,2,1,4,-5])
            self.assertEqual(proof["counts"]["remote"],1)
            with cc.registry(self.root) as db:
                db.execute("UPDATE used SET feature='{}'")
            with self.assertRaisesRegex(ValueError,"paired use"):
                paired_proofs(self.root,time.time())
    def test_local_recovery_proof(self):
        from scripts.cluster_comparison import paired_proofs
        ts=int(time.time()//900-3)*900
        batch=f"p15-USDT-{ts}-0"
        rows=[[0,1,1,1,1,0]]
        with patch("learning.paired15.chunks",return_value=[(batch,rows)]):
            lab.offer_pairs(self.root,time.time())
            with closing(queue.connect(self.root)) as q,q:
                q.execute("UPDATE jobs SET created=created-60")
            lab.fallback(self.root,time.time())
            result=paired_proofs(self.root,time.time())
            self.assertEqual(result["counts"],{"eligible":1,"local":1})
            self.assertFalse(result["remote"])
            rows[0][2]=3
            with self.assertRaisesRegex(ValueError,"paired computation"):
                paired_proofs(self.root,time.time())
    def test_disconnect_replay_and_rejoin(self):
        t=time.time()
        batch="p15b-USD-100000-0"
        payload=dict(task="paired",rows=[[42,-12,13,4,0]])
        lab.anonymous(self.root,batch,payload,"USD",t)
        work=self.claim()["jobs"][0]
        with patch.object(queue.time,"time",return_value=t+47):
            lab.fallback(self.root,t+47)
            self.assertFalse(self.status()["online"])
            self.assertFalse(self.finish(solve(work))["accepted"])
            self.assertEqual(self.claim()["jobs"],[])
            self.assertTrue(self.status()["online"])
            info=lab.summary(self.root)
            self.assertEqual(info["paired_micro"]["USD-5"]["deltas"],[0,-54,-29,-38,-42])
            self.assertEqual(info["features"]["paired"]["remote"],0)
    def test_anonymous_six(self):
        p=dict(task="paired",rows=[[10,1,3,-2,4,0],[3,2,0,1,5,0]])
        lab.anonymous(self.root,"p15-USDT-100000-0",p,"USDT",time.time())
        self.assertEqual(self.claim(risk_lab_v1=False)["jobs"],[])
        j=self.claim()["jobs"][0]
        self.assertTrue(self.finish(solve(j))["accepted"])
        lab.consume(self.root,time.time())
        self.assertEqual(lab.summary(self.root)["paired_micro"]["USDT-6"]["n"],2)
    def test_data_bounds_and_metrics(self):
        for rows in ([[1,True,2,3,0]],[[1,2,3,4,1]],[],[[0]*6]*129,[[0]*6,[0]*5]):
            self.assertFalse(risk.admissible(dict(task="paired",rows=rows)))
        self.assertFalse(o.sane_usage({"start":float("nan")}))
        self.assertEqual(metrics([-1,3,-2])["profit_factor"],1)
        self.assertEqual(metrics([-1,3,-2])["drawdown_closed_usd"],2)
        self.assertIsNone(metrics([])["sharpe_per_episode"])

