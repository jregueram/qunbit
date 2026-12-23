"""Dedicated nodes through the actual Qunbit HTTP dispatch; temporary portfolio only."""
import secrets
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from werkzeug.test import Client
from werkzeug.wrappers import Response
from agents.registry import Registry
from backend.identity import Accounts, Settings
from backend.server import Application
from backend import cluster_compute as cluster, cooperative_compute as public, research_pool as research
from paper_trading.v2_engine import Engine
from scripts.cluster_node import solve

class DedicatedCluster(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name);self.origin="http://127.0.0.1:8765"
        settings=Settings(self.origin)
        accounts=Accounts(self.root/"identity.sqlite3",settings)
        owner=dict(email="owner@example.invalid",password=secrets.token_urlsafe(20))
        accounts.email_register(**owner)
        roles=Registry(self.root/"agents.sqlite3");self.addCleanup(roles.close)
        self.app=Application(settings,accounts,Engine(self.root,roles),roles)
        self.admin=Client(self.app,Response);self.node=Client(self.app,Response)
        self.assertEqual(self.admin.post("/api/login",base_url=self.origin,headers={"Origin":self.origin},json=owner).status_code,200)
        self.cap=dict(threads=4,free_mib=24000,temp_c=61,plugged=True,battery_pct=100,cpu_pct=30)

    def post(self,client,path,body):
        return client.post("/api/cluster/"+path,base_url=self.origin,headers={"Origin":self.origin},json=body)

    def register(self,profile="dedicated"):
        grant=self.post(self.admin,"pair",{"profile":profile})
        self.assertEqual(grant.status_code,200,grant.json)
        key=secrets.token_hex(32)
        body=dict(code=grant.json["code"],credential=key,label="Test node")
        r=self.post(self.node,"enroll",body)
        self.assertEqual(r.status_code,200,r.json)
        return key,r.json["id"],body

    def claim(self,key,capacity=None):
        r=self.post(self.node,"claim",dict(credential=key,capacity=capacity or self.cap))
        self.assertEqual(r.status_code,200,r.json)
        return r.json

    def seed(self,n=4):
        for i in range(n):
            public.queue.submit(self.root,public.POOL,public.KIND,{"returns_bp":[i+1,-2,3],"private":"not sent"})

    def test_admin_and_single_use_pair(self):
        self.assertEqual(self.post(self.node,"pair",{"profile":"dedicated"}).status_code,401)
        self.assertEqual(self.node.get("/api/cluster/status",base_url=self.origin).status_code,401)
        key,nid,body=self.register()
        self.assertEqual(self.post(self.node,"enroll",dict(body,credential=secrets.token_hex(32))).status_code,401)
        self.assertEqual(self.post(self.node,"claim",dict(credential=secrets.token_hex(32),capacity=self.cap)).status_code,401)
        self.assertEqual(self.post(self.node,"control",dict(id=nid,action="pause")).status_code,401)
        self.assertEqual(self.post(self.node,"enroll",body).json["id"],nid)

    def test_real_four_slot_dispatch_and_private_isolation(self):
        key,nid,_=self.register()
        self.seed(6)
        public.queue.submit(self.root,"private-owner","analysis",{"private":"secret"})
        work=self.claim(key)
        self.assertEqual(work["slots"],4)
        self.assertEqual(len(work["jobs"]),4)
        self.assertTrue(all(set(j["payload"])=={"returns_bp"} for j in work["jobs"]))
        receipts=[solve(j) for j in work["jobs"]]
        r=self.post(self.node,"complete",dict(credential=key,results=receipts))
        self.assertEqual(r.status_code,200,r.json)
        self.assertTrue(all(x["accepted"] for x in r.json["receipts"]))
        self.assertEqual(self.post(self.node,"complete",dict(credential=key,results=receipts)).status_code,200)
        state=self.admin.get("/api/cluster/status",base_url=self.origin).json
        self.assertEqual(state["nodes"][0]["verified_24h"],4)
        self.assertEqual(state["queue"]["queued"],2)
        self.assertFalse(state["auxiliary_required"])

    def test_capacity_and_mobile_safety(self):
        key,_,_=self.register();self.seed(8)
        self.assertEqual(self.claim(key,dict(self.cap,temp_c=86))["slots"],0)
        self.assertEqual(self.claim(key,dict(self.cap,plugged=False,battery_pct=65))["slots"],4)
        self.assertEqual(self.claim(key,dict(self.cap,plugged=False,battery_pct=11))["slots"],4)
        self.assertEqual(self.claim(key,dict(self.cap,plugged=False,battery_pct=10))["slots"],0)
        self.assertEqual(self.claim(key,dict(self.cap,plugged=False,battery_pct=None))["slots"],0)
        self.assertEqual(self.claim(key,dict(self.cap,plugged=False,battery_pct=65,temp_c=85))["slots"],0)
        shared,_,_=self.register("balanced")
        self.assertEqual(self.claim(shared,dict(self.cap,plugged=False,battery_pct=65))["slots"],0)
        self.assertEqual(self.claim(key,dict(self.cap,temp_c=80))["slots"],2)
        m,_,_=self.register("mobile")
        self.assertEqual(self.claim(m,dict(self.cap,temp_c=39))["slots"],1)
        self.assertEqual(self.claim(m,dict(self.cap,temp_c=39,plugged=False,battery_pct=65))["slots"],0)
        self.assertEqual(self.claim(m,dict(self.cap,temp_c=43))["slots"],0)
        self.assertEqual(self.claim(m,dict(self.cap,temp_c=None))["slots"],0)

    def test_paused_revoked_and_cross_device(self):
        a,nid,_=self.register();b,_,_=self.register("balanced");self.seed(4)
        jobs=self.claim(a)["jobs"]
        result=solve(jobs[0])
        self.assertFalse(self.post(self.node,"complete",dict(credential=b,results=[result])).json["receipts"][0]["accepted"])
        self.assertEqual(self.post(self.admin,"control",dict(id=nid,action="pause")).status_code,200)
        self.assertEqual(self.claim(a)["slots"],0)
        self.assertEqual(self.post(self.node,"complete",dict(credential=a,results=[result])).status_code,409)
        self.assertEqual(len(self.claim(b)["jobs"]),2)
        self.assertEqual(self.post(self.admin,"control",dict(id=nid,action="revoke")).status_code,200)
        self.assertEqual(self.post(self.node,"claim",dict(credential=a,capacity=self.cap)).status_code,401)

    def test_local_fallback_after_disconnect(self):
        key,_,_=self.register()
        now=time.time()
        with patch.object(public.queue.time,"time",return_value=now):
            self.seed(1);job=self.claim(key)["jobs"][0]
        with patch.object(public.queue.time,"time",return_value=now+31):
            self.assertTrue(public.complete_on_hp(self.root))
            self.assertFalse(self.post(self.node,"complete",dict(credential=key,results=[solve(job)])).json["receipts"][0]["accepted"])

    def test_native_kernels_parity(self):
        for kind,p in [(public.KIND,{"returns_bp":[1,-2,3]}),(public.history.KIND,{"returns_bp":list(range(60))}),(research.NEWS,{"rows":[[1,1,2],[2,1,2],[0,3]]})]:
            result=solve({"kind":kind,"payload":p,"slot":0,"id":"x","token":"x"})["result"]
            self.assertEqual(result,public.summarize(p["returns_bp"]) if kind==public.KIND else research.public_result(kind,p))
