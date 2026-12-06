import json
import unittest
from unittest.mock import patch

from agents import role_queue
from agents.role_checks import SPECS
from agents.role_inference import infer


class QueueAnswers(unittest.TestCase):
    def setUp(self):
        sentences=SPECS[37][3]
        self.options={"B":sentences[0],"C":sentences[1],"A":sentences[2]}

    def test_mode_on_individual_first_turn_requires_both_complete_observations(self):
        for eligible,counts in ((None,{}),(None,{"pending":2}),("identificado",{"ready":1})):
            self.assertTrue(role_queue.applicable(37,self.options,{"next_eligible":eligible,"status_counts":counts}))
        for evidence in ({},{"status_counts":{}},{"next_eligible":None},{"next_eligible":{"estado":"campo ausente"},"status_counts":{}},
                         {"next_eligible":None,"status_counts":{"ready":True}}):
            self.assertFalse(role_queue.applicable(37,self.options,evidence))
        self.assertFalse(role_queue.applicable(38,self.options,{"next_eligible":None,"status_counts":{}}))

    def test_decoding_uses_the_models_two_declarations(self):
        for reading,letter in (({"hay_id":False,"hay_trabajos":False},"A"),
                               ({"hay_id":False,"hay_trabajos":True},"C"),
                               ({"hay_id":True,"hay_trabajos":True},"B")):
            self.assertEqual(role_queue.translate(self.options,reading),letter)
        with self.assertRaises(ValueError):
            role_queue.translate(self.options,{"hay_id":None,"hay_trabajos":False})

    def test_grounding_checks_both_booleans_and_absence_is_distinct(self):
        empty={"next_eligible":None,"status_counts":{}}
        waiting={"next_eligible":None,"status_counts":{"queued":2}}
        ready={"next_eligible":"identificado","status_counts":{"ready":3}}
        for evidence,ident,jobs in ((empty,False,False),(waiting,False,True),(ready,True,True)):
            self.assertTrue(role_queue.matches_evidence({"hay_id":ident,"hay_trabajos":jobs},evidence))
            self.assertFalse(role_queue.matches_evidence({"hay_id":ident,"hay_trabajos":not jobs},evidence))
        self.assertFalse(role_queue.matches_evidence({"hay_id":False,"hay_trabajos":False},{}))

    def test_prompt_excludes_answer_key_and_preserves_raw_model_output(self):
        model="gemma4:e2b"
        packet=dict(id=37,role="Cola",question="¿Qué registra la cola?",choices=self.options,
                    evidence={"next_eligible":None,"status_counts":{}},expected="NEVER TRANSMIT")
        raw='{"37":{"hay_id":false,"hay_trabajos":false}}'
        def sample(endpoint,payload,timeout,stopping):
            self.assertNotIn("NEVER TRANSMIT",json.dumps(payload))
            self.assertEqual(set(payload["format"]["properties"]["37"]["properties"]),{"hay_id","hay_trabajos"})
            return {"model":model,"done":True,"message":{"content":raw}}
        from contextlib import nullcontext
        with patch("agents.role_inference.compute_slot",return_value=nullcontext()), patch("agents.role_inference.background_request",sample):
            result=infer([{"role":37,"attempts":0}],[packet],model)
        self.assertEqual(result[37],"A")
        self.assertEqual(result.performance["raw_selection"],raw)
        self.assertEqual(result.performance["semantic_readings"],json.loads(raw))
        self.assertEqual(result.performance["selection_mode"],role_queue.MODE)
