"""Exercise the authenticated dedicated queue without a running server."""
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import cluster_compute as cc, compute_lab, compute_orchestrator as orch
from backend.identity import Denied
from scripts import cluster_node as client


class Refill(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.token=secrets.token_hex(32)
        self.nid=cc.enroll(self.root,dict(code=cc.pair(self.root,"dedicated")["code"],
                           credential=self.token,label="aux"))["id"]
        self.cap=dict(threads=4,free_mib=8192,physical=2,temp_c=49,plugged=True,battery_pct=50,
                      os="Linux",protocol=2,quant_grid_v1=True,risk_lab_v1=True,cpu_pct=18,
                      interactive=True,refill_v1=True)

    def submit(self,n=8):
        import time
        for i in range(n):
            compute_lab.anonymous(self.root,"test"+str(i),dict(task="regime",rows=[i]*120),"USD",time.time())

    def claim(self,**updates):
        return cc.work(self.root,"claim",dict(credential=self.token,capacity=dict(self.cap,**updates)))

    def complete(self,results,**updates):
        return cc.work(self.root,"complete",dict(credential=self.token,results=results,capacity=dict(self.cap,**updates)))

    def test_pipeline_burst_idempotence_and_deferral(self):
        import time
        self.submit()
        reply=self.claim()
        self.assertTrue(reply["refill_v1"])
        self.assertEqual([j["slot"] for j in reply["jobs"]],[0,1,2,3])
        first=list(map(client.solve,reply["jobs"]))
        ack=self.complete(first,plugged=False)
        self.assertTrue(all(r["accepted"] for r in ack["receipts"]))
        second=ack["next"]["jobs"]
        self.assertEqual(len(second),4)
        self.assertTrue({j["id"] for j in second}.isdisjoint(j["id"] for j in first))
        # Lost response: only get the outstanding leases, never another four.
        repeated=self.complete(first,plugged=False)
        self.assertEqual([j["id"] for j in second],[j["id"] for j in repeated["next"]["jobs"]])
        self.assertEqual(self.complete(list(map(client.solve,second)))["next"]["jobs"],[])
        self.assertEqual(compute_lab.consume(self.root,time.time()),8)
        self.assertEqual(compute_lab.consume(self.root,time.time()),0)
        self.assertEqual(cc.status(self.root)["nodes"][0]["accepted"],8)
        self.assertFalse((self.root/"paper_v2.sqlite3").exists())

    def test_critical_temperature_or_battery_stops_new_leases(self):
        self.submit()
        jobs=self.claim()["jobs"]
        ack=self.complete(list(map(client.solve,jobs)),temp_c=85)
        self.assertEqual(ack["next"]["slots"],0)
        self.assertEqual(ack["next"]["jobs"],[])
        self.assertEqual(len(ack["receipts"]),4)
        for args,n in [({"plugged":False,"battery_pct":10},0),({"plugged":False,"battery_pct":11},4),
                       ({"free_mib":400},0),({"threads":2},2),({"temp_c":79},2),({"temp_c":None},1),
                       ({"cpu_pct":98},0),({"plugged":False,"temp_c":71},2),({"refill_v1":False},1)]:
            self.assertEqual(self.claim(**args)["slots"],n,args)
        self.assertFalse(orch.route("dedicated",dict(self.cap,plugged=False),0,4)["quant_grid_v1"])

    def test_rejected_inputs_and_pause(self):
        self.submit()
        with self.assertRaises(Denied):self.claim(refill_v1=1)
        first=list(map(client.solve,self.claim()["jobs"]))
        with self.assertRaises(Denied):self.complete(first,refill_v1=False)
        self.assertEqual(cc.status(self.root)["nodes"][0]["accepted"],0)
        cc.control(self.root,self.nid,"pause")
        with self.assertRaises(Denied):self.complete(first)
        self.assertEqual(cc.status(self.root)["queue"]["queued"],8)
        cc.control(self.root,self.nid,"resume")
        self.assertEqual(len(self.claim()["jobs"]),4)

    def test_private_connection_only_and_dropped_posts(self):
        from unittest.mock import Mock
        self.assertRaises(ValueError,client.Channel,"http://example.invalid")
        with patch.object(client,"HTTPSConnection") as connect:
            conn=connect.return_value
            conn.getresponse.side_effect=[Mock(status=200,read=lambda n:b'{"ok":true}'),
                Mock(status=307,read=lambda n:b''),TimeoutError(),Mock(status=200,read=lambda n:b'x'*n)]
            bridge=client.Channel("https://fixture.ts.net")
            self.assertTrue(bridge.post("claim",{})["ok"])
            for error in [client.HTTPError,TimeoutError,ValueError]:
                with self.assertRaises(error):bridge.post("complete",{})
            self.assertEqual(conn.request.call_count,4)
            self.assertEqual(conn.close.call_count,3)
            self.assertEqual(connect.call_count,1)
            self.assertEqual(conn.request.call_args.args[1],"/api/cluster/complete")

    def test_invalid_lanes_rejected_before_work(self):
        for slots in ([0,0],[True],[4],[-1]):
            with self.assertRaises(ValueError):
                client.dispatch_lanes([None]*4,[{"slot":k} for k in slots])

    def test_incremental_window_and_restart(self):
        w=compute_lab.Worker(self.root)
        with patch("learning.paired15.chunks",return_value=[]) as run:
            w.new_pairs(self.root,90000+1050)
            w.new_pairs(self.root,90000+1060)
            self.assertEqual(run.call_count,1)
            w.new_pairs(self.root,90900+1050)
            self.assertEqual(run.call_count,2)
            self.assertEqual(run.call_args.kwargs["since"],90000)
            run.side_effect=ValueError("interrupted")
            with self.assertRaises(ValueError):w.new_pairs(self.root,91800+1050)
            run.side_effect=None
            w.new_pairs(self.root,91800+1050)
            self.assertEqual(run.call_args.kwargs["since"],90900)
            compute_lab.Worker(self.root).new_pairs(self.root,91800+1050)
            self.assertIsNone(run.call_args.kwargs.get("since"))
