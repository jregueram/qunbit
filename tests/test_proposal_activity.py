"""Paper review attribution and the evidence actually attached to that proposal."""
import json
import sqlite3
import tempfile
from contextlib import closing
import unittest
from pathlib import Path

from backend.qwen_activity import activity
from backend.qwen_history import page as history
from backend.proposal_activity import review_text, routing_evidence
from agents.opportunity_routing import sealed


def routing():
    return sealed(dict(policy="hp-specialists-on-demand-v1",state="ready",requested_roles=[13,24],queued_roles=[],
                observed=2,roles_verified=1,participants=[
                    dict(model="modelo-X",kind="reasoning",roles=[13],origin="historical"),
                    dict(model="indice-Y",kind="embedding",roles=[13],origin="retrieval")]))


class ReviewActivity(unittest.TestCase):
    def test_review_stage_comes_from_policy_and_failed_attempt_has_no_model_or_opinion(self):
        for policy,label in [("pretrade-independent-v1","previa"),("shadow-v2-paper-memory","de contraste"),(None,"registrada")]:
            title,detail=review_text(dict(seq=402,state="failed",opinion=None,policy=policy))
            self.assertIn(label,title)
            self.assertIn("402",title)
            self.assertIn("No consta un dictamen",detail)
            self.assertNotIn("Qwen",title+detail)
        self.assertIsNone(routing_evidence({"pretrade_consensus":{"status":"expired"}}))

    def test_empty_or_partial_specialist_context_does_not_require_models_or_votes(self):
        from backend.proposal_activity import scope_text
        proof=routing()
        fields=routing_evidence({"action":"pass","pretrade_consensus":{"routing_evidence":proof}})
        self.assertEqual(fields["observed"],2)
        self.assertEqual(fields["participants"][0]["origin"],"historical")
        self.assertNotIn("votes_pass",fields)
        blank=sealed(dict({k:v for k,v in proof.items() if k!="digest"},observed=0,roles_verified=0,participants=[]))
        self.assertEqual(scope_text(routing_evidence({"action":"pass","pretrade_consensus":{"routing_evidence":blank}})),
            "La operación pasó los controles del motor. En esta propuesta no consta una aportación de un modelo local.")
        self.assertIsNone(routing_evidence({"pretrade_consensus":{"team_evidence":{"policy":"hp-team-10-v1"}}}))

    def test_demand_history_explains_native_control_without_attributing_votes(self):
        from backend.qwen_history import pretrade_detail
        name="hp-specialists-on-demand-v1"
        pending={"action":"pending","pretrade_required":{"compute_policy":name}}
        self.assertNotIn("esperando",pretrade_detail(pending))
        for status,opinion,reason in [("timely","PASS",""),("timely","WAIT","precio no vigente"),
                                      ("not_consulted",None,"liquidez insuficiente")]:
            text=pretrade_detail({"action":"pass" if opinion=="PASS" else "wait","reason":reason,
                                 "pretrade_consensus":{"policy":name,"status":status,"hp_opinion":opinion}})
            self.assertNotIn("voto",text)
            self.assertIn(reason or "motor",text)
        historical=pretrade_detail({"action":"pass","pretrade_consensus":{"policy":"old","status":"timely","hp_opinion":"PASS"}})
        self.assertIn("votos",historical)

    def test_history_and_paged_opinions_use_exact_sequence_not_another_attempt_of_same_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            proof=routing()
            with closing(sqlite3.connect(root/"qwen-final.sqlite3")) as db, db:
                db.executescript("""CREATE TABLE decision_history(id,at,body);
                    CREATE TABLE model_reviews(seq INTEGER PRIMARY KEY,started,finished,expires,state,opinion,policy);""")
                for n,at in [(1,100),(3,200)]:
                    initial=dict(side="buy",market="mexc:CENTUSDT",action="pending",pretrade_required={"request_id":"shared"})
                    db.execute("INSERT INTO decision_history VALUES(?,?,?)",("shared",at,json.dumps(initial)))
                    end=dict(seq=n,status="expired" if n==1 else "timely",hp_opinion=None if n==1 else "PASS")
                    if n==3:end["routing_evidence"]=proof
                    final=dict(initial,action="wait" if n==1 else "pass",pretrade_consensus=end)
                    db.execute("INSERT INTO decision_history VALUES(?,?,?)",("shared",at,json.dumps(final)))
                    db.execute("INSERT INTO model_reviews VALUES(?,?,?,?,?,?,?)",
                               (n,at+1,at+4,at+8,"failed" if n==1 else "timely",None if n==1 else "PASS","pretrade-independent-v1"))
            with closing(sqlite3.connect(root/"autonomous-optimizer.sqlite3")) as db, db:
                db.execute("CREATE TABLE cycles(started,finished,report,error)")
                db.executemany("INSERT INTO cycles VALUES(?,?,NULL,NULL)",[(500+i,501+i) for i in range(20)])
            recent=activity(root,{},root)
            self.assertFalse(any(item["kind"]=="opinions" for item in recent["items"]))
            second=activity(root,{"before":recent["next"]},root)
            by_id={row["id"]:row for row in second["items"]}
            prior=by_id["opinions-1"]; next_review=by_id["opinions-3"]
            self.assertNotIn("routing_evidence",prior)
            self.assertIn("sin autorización",prior["summary"])
            self.assertIn("previa",next_review["headline"])
            self.assertEqual(next_review["routing_evidence"]["digest"],proof["digest"])
            self.assertIn("modelo-X, indice-Y",next_review["detail"])
            entry=next(r for r in history(root,{"kind":"decisions"},root)["items"] if r.get("routing_evidence"))
            self.assertEqual(entry["routing_evidence"],next_review["routing_evidence"])
            self.assertNotIn("votos",entry["detail"])
