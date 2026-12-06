import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock
from backend.identity import Denied
from backend.qwen_peer import compute_share, note_ready, request
from learning.qwen_rules import record_decision
from learning.qwen_proposal_review import step


class PeerReviewTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        record_decision(self.root,"demo",dict(at=99,market="DEMO",side="buy",physical=[],
            action="pass",evidence=dict(route="core",book={"ask_at":98,"bid_at":97})))

    def lease(self,device):
        return request(self.root,"owner",dict(action="peer_task",device_id=device),100)["task"]

    def test_owner_bound_and_multiple_independent_votes(self):
        for device,op in [("tablet","PASS"),("other","WAIT")]:
            job=self.lease(device)
            self.assertEqual(self.lease(device),job)
            body=dict(action="peer_vote",device_id=device,opinion=op,task_id=job["id"],token=job["token"])
            for owner,dev in [("different",device),("owner",device+"x")]:
                with self.assertRaises(Denied):
                    request(self.root,owner,dict(body,device_id=dev),101)
            self.assertTrue(request(self.root,"owner",body,101)["accepted"])
            self.assertTrue(request(self.root,"owner",body,102)["accepted"])
            with self.assertRaises(Denied):
                request(self.root,"owner",dict(body,opinion="WAIT" if op=="PASS" else "PASS"),103)
        infer=Mock(return_value="WAIT")
        self.assertTrue(step(self.root,infer,lambda:104))
        self.assertEqual(sorted(v["opinion"] for v in infer.call_args.args[0]["device_opinions"]),["PASS","WAIT"])
        self.assertIsNone(self.lease("third"))
        with closing(sqlite3.connect(self.root/"qwen-final.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT state,hp_opinion FROM peer_consensus").fetchone(),("timely","WAIT"))
            self.assertEqual(json.loads(db.execute("SELECT body FROM decisions").fetchone()[0])["action"],"pass")

    def test_wait_for_reserved_peer_or_record_abstention(self):
        for device in ("first","second"):
            job=self.lease(device)
            if device=="first":
                request(self.root,"owner",dict(action="peer_vote",device_id=device,opinion="PASS",
                    task_id=job["id"],token=job["token"]),101)
        infer=Mock(return_value="WAIT")
        self.assertFalse(step(self.root,infer,lambda:104))
        infer.assert_not_called()
        self.assertTrue(step(self.root,infer,lambda:136))
        self.assertCountEqual([v["opinion"] for v in infer.call_args.args[0]["device_opinions"]],["PASS","ABSTAIN"])

    def test_independent_inference_does_not_take_hp_while_devices_are_voting(self):
        self.lease("tablet")
        infer=Mock(return_value="WAIT")
        self.assertFalse(step(self.root,infer,lambda:108))
        infer.assert_not_called()
        self.assertTrue(step(self.root,infer,lambda:158))
        infer.assert_not_called()

    def test_compute_share_is_measured_owner_scoped_and_windowed(self):
        for device in ("tablet","legacy"):
            job=self.lease(device)
            body=dict(action="peer_vote",device_id=device,opinion="PASS",task_id=job["id"],token=job["token"])
            if device=="tablet":
                body["inference_ms"]=2000
            request(self.root,"owner",body,105)
            request(self.root,"owner",body,106)
        note_ready(self.root,"other","secret","Other device",105)
        with closing(sqlite3.connect(self.root/"qwen-final.sqlite3")) as db,db:
            db.execute("INSERT INTO peer_consensus VALUES(1,105,150,'timely','[]','PASS',111)")
        result=compute_share(self.root,"owner",112)
        devices={r["device"]:r for r in result["devices"]}
        self.assertEqual(set(devices),{"tablet","legacy","server"})
        self.assertEqual(result["measured_ms"],8000)
        self.assertEqual(devices["server"]["pct"],75)
        self.assertEqual(devices["tablet"]["pct"],25)
        self.assertEqual(devices["legacy"]["unmeasured"],1)
        self.assertEqual(devices["tablet"]["unmeasured"],0)
        self.assertTrue(devices["legacy"]["online"])
        self.assertEqual(compute_share(self.root,"owner",404)["measured_ms"],7000)
        expired=compute_share(self.root,"owner",412)
        self.assertTrue(all(r["pct"] is None for r in expired["devices"]))
        previous={r["device"]:r.get("last_pct") for r in expired["devices"]}
        self.assertEqual(previous,{"server":75,"tablet":25,"legacy":None})
        self.assertFalse(expired["devices"][1]["online"])

    def test_expired_task_rejected(self):
        job=self.lease("tablet")
        with self.assertRaises(Denied):
            request(self.root,"owner",dict(action="peer_vote",device_id="tablet",opinion="PASS",
                task_id=job["id"],token=job["token"]),job["expires"])
