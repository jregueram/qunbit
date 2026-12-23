import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing

from backend.qwen_peer import await_pretrade, compute_share, request
from learning.qwen_proposal_review import step
from agents import opportunity_routing as routing
from unittest.mock import patch


class PretradeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.path = self.directory / "qwen-pretrade.json"
        self.path.write_text(json.dumps({"owner":"test", "devices":["tablet","phone"]}))
        self.facts = dict(at=100.,market="gate:PAIR",side="buy",quantity="10",action="pass",physical=[],
                          evidence={"route":"extended","gross_chf":"10","fee_chf":".10","expires":140., "book": {"bid_at":99., "ask_at":99.}})
        self.now=100.

    def test_native_buy_reprices_after_real_mobile_receipt(self):
        self.facts.update(native_authorization=dict(account_scope="owner",intent=dict(epoch_sha256="E")))
        self.facts["evidence"]["native_forecast"]=dict(model_input_digest="m",bar_sha256="h")
        self.lease("tablet")
        first=await_pretrade(self.directory,"native-first",self.facts,lambda:self.now)
        self.assertEqual(first["action"],"wait")
        self.assertEqual(first["pretrade_consensus"]["peer_review"],"defer")
        self.vote("tablet","PASS")
        self.now+=14
        self.facts.update(at=self.now)
        second=await_pretrade(self.directory,"native-second",self.facts,lambda:self.now)
        self.assertEqual(second["action"],"pass")
        proof=second["pretrade_consensus"]
        self.assertEqual(proof["peer_review"],"reviewed")
        self.assertLess(proof["votes"][0]["received"],proof["finished"])
        self.assertNotEqual(proof["seq"],proof["votes"][0]["source_seq"])

    def lease(self,device,owner="test"):
        return request(self.directory,owner,dict(action="peer_task",device_id=device),self.now)["task"]

    def vote(self,device,opinion):
        lease=self.lease(device)
        self.assertIsNotNone(lease)
        self.now+=.25
        request(self.directory,"test",dict(action="peer_vote",device_id=device,opinion=opinion,inference_ms=200,
            task_id=lease["id"],token=lease["token"]),self.now)

    def simulate(self, hp="PASS", votes=(), finish=105., run_hp=True):
        inferences = []
        original_review=routing.review
        if not run_hp:
            self.now=141.
        def observed_review(*args):
            inferences.append(args[2])
            self.assertIsNone(self.lease("unknown"))
            self.assertIsNone(self.lease("phone","outsider"))
            for device, opinion in votes:
                self.vote(device,opinion)
            result=original_review(*args)
            if hp=="WAIT":
                result.pop("digest")
                result["opinion"]="WAIT"
                result["reason"]="Veto de riesgo confirmado para esta medici?n."
                result=routing.sealed(result)
            self.now=finish
            return result
        with patch.object(routing,"review",side_effect=observed_review):
            outcome=await_pretrade(self.directory,"request1",self.facts,lambda:self.now)
        return outcome,inferences

    def test_independent_hp_authorizes_without_waiting_for_the_second_device(self):
        outcome, seen = self.simulate(votes=[("tablet", "WAIT")])
        proof = outcome["pretrade_consensus"]
        self.assertEqual(outcome["action"], "pass")
        self.assertEqual((proof["policy"], proof["hp_opinion"]), (routing.POLICY, "PASS"))
        self.assertEqual(proof["votes"],[])
        with closing(sqlite3.connect(self.directory/"qwen-final.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT device,opinion FROM peer_leases").fetchone(),("tablet","WAIT"))
        self.assertEqual(len(seen), 1)
        self.assertLess(proof["finished"], proof["expires"])

    def test_hp_alone_is_sufficient_with_two_registered_but_offline_devices(self):
        outcome, seen = self.simulate()
        self.assertEqual((outcome["action"], len(seen)), ("pass", 1))
        self.assertEqual(outcome["pretrade_consensus"]["votes"], [])
        self.assertEqual(outcome["pretrade_consensus"]["routing_evidence"]["participants"],[])

    def test_two_optional_passes_cannot_override_hp_wait(self):
        outcome, seen = self.simulate(hp="WAIT", votes=[("tablet","PASS"), ("phone","PASS")])
        self.assertEqual((outcome["action"], len(seen)), ("wait", 1))
        self.assertEqual(outcome["pretrade_consensus"]["hp_opinion"], "WAIT")

    def test_missing_and_late_hp_never_authorize(self):
        outcome, seen = self.simulate(run_hp=False)
        self.assertEqual((outcome["action"], len(seen)), ("wait", 0))
        self.assertEqual(outcome["pretrade_consensus"]["status"], "expired")

    def test_late_ballot_is_recorded_but_never_authorizes(self):
        outcome, seen = self.simulate(finish=141.)
        self.assertEqual((outcome["action"], len(seen)), ("wait", 1))
        self.assertEqual(outcome["pretrade_consensus"]["status"],"expired")
        self.assertEqual(outcome["pretrade_consensus"]["routing_evidence"]["participants"],[])
        self.assertFalse(step(self.directory,lambda _:self.fail("duplicated single-model review"),lambda:self.now))

    def test_missing_device_roster_still_requires_and_accepts_the_hp_ballot(self):
        self.path.unlink()
        outcome, seen = self.simulate()
        self.assertEqual((outcome["action"], len(seen)), ("pass", 1))
        self.assertEqual(outcome["pretrade_consensus"]["votes"], [])

    def test_historical_legacy_ballot_keeps_its_two_distinct_phases(self):
        from learning.qwen_rules import record_decision
        pending = dict(self.facts, action="pending", pretrade_required={"owner":"test","devices":["tablet","phone"]})
        record_decision(self.directory, "historical_request", pending)
        self.vote("tablet", "WAIT")
        seen = []

        def infer(facts):
            seen.append(facts)
            self.now += 2.
            return "WAIT" if facts["review_stage"] == "own_ballot" else "PASS"

        self.assertTrue(step(self.directory, infer, lambda: self.now))
        self.assertFalse(step(self.directory, infer, lambda: self.now))
        self.vote("phone", "PASS")
        self.assertTrue(step(self.directory, infer, lambda: self.now))
        self.assertEqual([f["review_stage"] for f in seen], ["own_ballot","final_arbitration"])
        self.assertEqual(seen[1]["hp_vote"], "WAIT")
        self.assertEqual({v["device"] for v in seen[1]["device_opinions"]}, {"tablet","phone"})
        hp = compute_share(self.directory, "test", self.now)["devices"][0]
        self.assertEqual((hp["last_ballot_ms"], hp["last_arbitration_ms"], hp["last_ms"], hp["ms"]),
                         (2000, 2000, 4000, 4000))
