import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock
from backend.identity import Denied
from backend.qwen_peer import request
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

    def test_expired_task_rejected(self):
        job=self.lease("tablet")
        with self.assertRaises(Denied):
            request(self.root,"owner",dict(action="peer_vote",device_id="tablet",opinion="PASS",
                task_id=job["id"],token=job["token"]),job["expires"])
