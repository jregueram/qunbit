"""Automatic paper authorization uses only the native decision and any already-available specialist evidence."""
import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agents import opportunity_routing as routing
from backend.qwen_peer import await_pretrade, request, source_roles
from learning.qwen_proposal_review import step
from learning.qwen_rules import record_decision
from paper_trading.qwen_execution import current, journal_matches


class OnDemandAuthorization(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.d=Path(tmp.name);self.t=1000.
        (self.d/"qwen-pretrade.json").write_text('{"owner":"p","devices":["tablet"]}',encoding="utf-8")

    def proposal(self,route,side):
        prices={"gross_chf_cents":1000,"fee_chf_cents":10} if route=="core" else {"gross_chf":"10","fee_chf":".10"}
        return dict(at=self.t,market="kraken:TEST",side=side,quantity="1",action="pass",physical=[],
            evidence=dict(route=route,book={"ask_at":self.t,"bid_at":self.t},expires=self.t+45,
                          source_roles=[13],signal_cycle=7,context_id="test-signal",**prices))

    def test_every_side_and_route_without_models_or_devices_and_bound_to_original(self):
        for route in ("core","extended"):
            for side in ("buy","sell"):
                with self.subTest(route=route,side=side):
                    req=route+side
                    final=await_pretrade(self.d,req,self.proposal(route,side),lambda:self.t,
                                         sleep=lambda _:self.fail("The model is not a blocking approval"))
                    p=final["pretrade_consensus"]
                    self.assertEqual((final["action"],p["policy"],p["routing_evidence"]["state"]),("pass",routing.POLICY,"ready"))
                    self.assertFalse(p["routing_evidence"]["participants"])
                    self.assertTrue(current(final,"kraken:TEST",side,1,1000,10,self.t))
                    self.assertTrue(journal_matches(self.d,req,final))
                    self.assertFalse(current(final,"kraken:TEST",side,1,1000,10,self.t+45))
                    self.assertFalse(journal_matches(self.d,req+"other",final))
                    altered=dict(final,quantity="2")
                    record_decision(self.d,req,altered)
                    self.assertFalse(journal_matches(self.d,req,altered))
                    forged=dict(p["routing_evidence"],proposal_hash="f"*64)
                    changed=dict(final,pretrade_consensus=dict(p,routing_evidence=forged))
                    record_decision(self.d,req,changed)
                    self.assertFalse(journal_matches(self.d,req,changed))

    def test_source_and_optional_computation_never_holds_or_reopens_the_native_order(self):
        verdict={"contributors":[{"id":13,"applied":True},{"id":5,"applied":False},{"id":13,"applied":True}]}
        self.assertEqual(source_roles(verdict),[{"id":13,"data_at":None,"applied":True,"effect":None,"weight_bps":None,"veto":None}])
        values={"id":12,"data_at":"2026-12-06T04:20:00+00:00","applied":True,"effect":.25,"weight_bps":428,"veto":False}
        self.assertEqual(source_roles({"contributors":[values]}),[values])
        self.assertIsNone(source_roles({"contributors":[dict(values,effect=float("nan"))]})[0]["effect"])
        self.assertEqual(source_roles({"contributors":None}),[])
        proposal=self.proposal("extended","buy")
        with patch.object(routing,"review",side_effect=sqlite3.OperationalError("optional journal busy")):
            with self.assertLogs("backend.qwen_peer",level="WARNING"):
                final=await_pretrade(self.d,"optional",proposal,lambda:self.t)
        self.assertEqual(final["action"],"pass")
        self.assertTrue(journal_matches(self.d,"optional",final))
        self.assertFalse(step(self.d,lambda *_:self.fail("duplicate pretrade inference"),lambda:self.t))
        lease=request(self.d,"p",dict(action="peer_task",device_id="tablet"),self.t)["task"]
        self.assertIsNotNone(lease)
        request(self.d,"p",dict(action="peer_vote",device_id="tablet",task_id=lease["id"],token=lease["token"],
                opinion="WAIT"),self.t+1)
        self.assertFalse(step(self.d,lambda *_:self.fail("Android became a blocking arbitration"),lambda:self.t+1))
        self.assertTrue(journal_matches(self.d,"optional",final))

    def test_prior_veto_expiry_and_mandatory_journal_failure_are_preserved(self):
        proposal=self.proposal("core","sell")
        with patch.object(routing,"review",side_effect=AssertionError("vetoed proposal consulted specialist")):
            prior=await_pretrade(self.d,"prior",dict(proposal,action="wait",authority="risk",reason="Límite"),lambda:self.t)
        self.assertEqual((prior["action"],prior["reason"],prior["pretrade_consensus"]["status"]),("wait","Límite","not_consulted"))
        late=await_pretrade(self.d,"late",proposal,lambda:self.t+60)
        self.assertEqual((late["action"],late["pretrade_consensus"]["status"]),("wait","expired"))
        with patch("learning.qwen_rules.record_decision",side_effect=sqlite3.OperationalError("mandatory ledger busy")):
            with self.assertLogs("backend.qwen_peer",level="ERROR"):
                blocked=await_pretrade(self.d,"mandatory",proposal,lambda:self.t)
        self.assertEqual((blocked["action"],blocked["pretrade_consensus"]["status"]),("wait","journal_unavailable"))
        self.assertFalse(journal_matches(self.d,"mandatory",blocked))
