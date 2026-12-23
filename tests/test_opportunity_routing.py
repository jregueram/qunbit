from contextlib import closing, ExitStack
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from agents import opportunity_routing as route
from agents.role_advisory import connect
from agents.role_checks import VERSION,exercise,materialize
from agents.role_inference import assignment


class OpportunityRouting(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.at=time.time()
        self.stamp=datetime.fromtimestamp(self.at-4,timezone.utc).isoformat()
        self.decision={"at":self.at,"action":"pass","market":"mexc:INXUSDT","side":"buy",
                       "evidence":{"route":"extended","source_roles":[{"id":13,"data_at":self.stamp}]}}
    def run_review(self):
        return route.review(self.root,"key",self.decision,self.at,"f"*64)
    def seed(self,veto,stamp=None):
        date=stamp or self.stamp
        source={"metrics":{"veto":veto},"status":"funcional","data_at":date}
        raw=json.dumps(source)
        fp=sha256(raw.encode()).hexdigest()
        test=exercise(13,source,fp)
        choice=test["expected"]
        model=assignment(13)["model"]
        with closing(connect(self.root)) as db,db:
            db.execute("INSERT INTO cohorts(seq,cycle,source_at,captured,protocol) VALUES(1,'12',?,?,?)",
                       (date,self.at-4,VERSION))
            db.execute("""INSERT INTO role_receipts(role,cycle,source_json,fingerprint,source_at,source_status,
                requested_model,actual_model,state,summary,started,finished,skills_supplied,check_version,
                model_choice,grounding) VALUES(13,'12',?,?,?,'funcional',?,?,'completed',?,?,?,'[]',?,?,'supported')""",
                       (raw,fp,date,model,model,materialize(test,choice),self.at-3,self.at-1,VERSION,choice))
            db.execute("INSERT INTO role_choices VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       ('12',13,self.at-3,VERSION,test["question"],json.dumps(test["choices"]),model,choice,choice,1,'[]'))
    def test_offline_commits_native_eligibility(self):
        with ExitStack() as stack:
            for f in ("socket.socket","subprocess.Popen"):
                stack.enter_context(patch(f,side_effect=AssertionError("provider on order path")))
            r=self.run_review()
            self.assertEqual((r["opinion"],r["observed"],r["queued_roles"]),("PASS",0,[13]))
            proof={"policy":route.POLICY,"proposal_hash":"f"*64,"routing_evidence":r}
            self.assertTrue(route.matches(self.root,"key",proof))
            self.assertFalse(route.matches(self.root,"different",proof))
            self.assertFalse(route.matches(self.root,"key",dict(proof,routing_evidence=dict(r,observed=8))))
    def test_raw_evidence_and_actual_model_can_contribute(self):
        self.seed(True)
        r=self.run_review()
        self.assertEqual((r["opinion"],r["impact"],r["observed"],r["queued_roles"]),("WAIT","specialist_risk_veto",1,[]))
        self.assertEqual(r["participants"][0]["model"],assignment(13)["model"])
        self.decision["evidence"]["source_roles"]=[13]
        r=self.run_review()
        self.assertEqual((r["opinion"],r["impact"]),("PASS","context"))
    def test_experimental_comparison_has_no_order_authority(self):
        from agents.role_advisory import context
        self.seed(True)
        with closing(connect(self.root)) as db,db:
            raw=db.execute("SELECT source_json FROM role_receipts").fetchone()[0]
            new=json.dumps(dict(json.loads(raw),native_specialist=True,review_receipt="a"*64))
            db.execute("UPDATE role_receipts SET source_json=?,fingerprint=?",(new,sha256(new.encode()).hexdigest()))
        self.assertEqual(len(context(self.root,now=self.at)),1)
        self.assertEqual(context(self.root,now=self.at,operational=True),[])
        self.assertEqual(self.run_review()["observed"],0)
    def test_old_input_cannot_veto_current_trade(self):
        old=datetime.fromtimestamp(self.at-3600,timezone.utc).isoformat()
        self.seed(True,old)
        self.decision["evidence"]["source_roles"]=[{"id":13,"data_at":old}]
        self.assertEqual((self.run_review()["opinion"],self.run_review()["observed"]),("PASS",0))
    def test_locked_optional_database_yields_promptly(self):
        self.seed(True)
        with closing(sqlite3.connect(self.root/"agent-advisory.sqlite3")) as locked:
            locked.execute("BEGIN EXCLUSIVE")
            t=time.monotonic()
            r=self.run_review()
            self.assertLess(time.monotonic()-t,1.0)
            self.assertEqual((r["opinion"],r["observed"]),("PASS",0))
    def test_native_veto_preserved_and_queued_roles_come_from_journal(self):
        r=self.run_review()
        self.assertEqual(route.pending_roles(self.root,self.at),[])
        with closing(sqlite3.connect(self.root/"qwen-final.sqlite3")) as db,db:
            db.execute("CREATE TABLE decision_history(body)")
            db.execute("INSERT INTO decision_history VALUES(?)",
                       (json.dumps({"pretrade_consensus":{"routing_evidence":r}}),))
        self.assertEqual(route.pending_roles(self.root,self.at+10),[13])
        self.assertEqual(route.pending_roles(self.root,self.at+1000),[])
        self.decision.update(action="wait",reason="Veto vigente")
        self.assertEqual((self.run_review()["opinion"],self.run_review()["requested_roles"]),("WAIT",[]))
