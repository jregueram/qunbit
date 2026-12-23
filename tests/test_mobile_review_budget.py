import json
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import sqlite3
import tempfile
import unittest

from backend.identity import Denied
from backend.qwen_peer import request
from backend.mobile_review import mobile_prompt, MAX_PROMPT_BYTES, INTRO


class MobileReview(unittest.TestCase):
    def setUp(self):
        self.directory=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db=self.directory/"qwen-final.sqlite3"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE decision_history(id,at,body)")

    def add(self, facts):
        raw=json.dumps(facts,ensure_ascii=False)
        with closing(sqlite3.connect(self.db)) as db,db:
            db.execute("INSERT INTO decision_history VALUES('s',100,?)",(raw,))
        return raw

    def test_bounded_projection_preserves_financial_and_veto_evidence_and_hides_private_routing(self):
        roles=[dict(id=i,data_at="2026-12-06T15:09:50.482316+00:00",applied=True,
                    effect=i/721,weight_bps=250,veto=i in (12,13)) for i in range(1,41)]
        facts=dict(at=100,market="mexc:BULLAUSDT",side="buy",quantity="2138.71",
                   evidence=dict(expires=150,source_roles=roles,fee_chf="0.10",gross_chf="12.09",
                                 book={"bid":"0.005631618300"},campaign_limits={"permitted_cents":1344}),
                   physical=[{"provider":"IBM","accepted":True,"target_pct":0}],
                   pretrade_required={"owner":"owner","devices":["d"],"digest":"internal"})
        raw=self.add(facts)
        task=request(self.directory,"owner",dict(action="peer_task",device_id="d"),110)["task"]
        self.assertLessEqual(len(task["prompt"].encode()),MAX_PROMPT_BYTES)
        self.assertEqual(task["diagnostics_version"],1)
        packet=json.loads(task["prompt"].removeprefix(INTRO))
        for key in ("market","quantity","side","physical"):self.assertEqual(packet[key],facts[key])
        self.assertEqual(packet["roles_summary"]["veto_ids"],[12,13])
        self.assertEqual((packet["roles_summary"]["applied"],packet["gross_chf"],packet["fee_chf"]),(40,"12.09","0.10"))
        self.assertEqual(packet["campaign_limits"],facts["evidence"]["campaign_limits"])
        self.assertEqual(packet["review_expires"],task["expires"])
        self.assertEqual(packet["record_sha256"],sha256(raw.encode()).hexdigest())
        self.assertNotIn("pretrade_required",packet)

    def test_unrepresentable_physical_constraints_do_not_issue_optional_lease(self):
        self.add(dict(at=100,evidence={"expires":150},physical=[{"evidence":"x"*3500}]))
        self.assertIsNone(request(self.directory,"owner",dict(action="peer_task",device_id="d"),110)["task"])
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM peer_leases").fetchone()[0],0)

    def test_diagnostic_is_fenced_and_does_not_become_vote(self):
        self.add(dict(at=100,evidence={"expires":150}))
        task=request(self.directory,"owner",dict(action="peer_task",device_id="d"),110)["task"]
        packet=dict(device_id="d",task_id=task["id"],token=task["token"],status="error",
                    error_code="context_limit",action="peer_observation")
        for invalid in [dict(packet,error_code=["arbitrary"]),dict(packet,status="late"),
                        dict(packet,error_code="message from stderr"),dict(packet,device_id="d2")]:
            with self.assertRaises(Denied):request(self.directory,"owner",invalid,115)
        self.assertTrue(request(self.directory,"owner",packet,115)["accepted"])
        self.assertTrue(request(self.directory,"owner",packet,115)["accepted"])
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT code FROM peer_error_codes").fetchall(),[("context_limit",)])
            self.assertEqual(db.execute("SELECT opinion FROM peer_leases").fetchall(),[(None,)])
