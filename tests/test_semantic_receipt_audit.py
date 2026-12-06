import json
import unittest

from agents.role_checks import exercise
from agents.role_queue import PROMPT, translate
from scripts.verify_role_coverage import checked_queue_attempt


class SemanticReceiptAudit(unittest.TestCase):
    def setUp(self):
        self.sample = exercise(37, {"status":"funcional", "metrics":{"next_eligible":None, "status_counts":{}}}, "a"*64)
        self.question = self.sample["question"]
        self.options = self.sample["choices"]
        self.reading = {"hay_id":False, "hay_trabajos":False}

    def entry(self, reading, **changes):
        raw = {"37":reading}
        batch = dict(selection_mode="queue-booleans-v1", raw_selection=json.dumps(raw),
                     semantic_prompt=PROMPT, semantic_readings=raw)
        return dict(question=self.question+"\n"+PROMPT, choice=translate(self.options,reading),
                    batch_performance=json.dumps(dict(batch,**changes)))

    def audit(self, entry):
        return checked_queue_attempt(entry,self.options,self.sample,(self.question,))

    def test_physical_reading_matches(self):
        self.assertIs(self.audit(self.entry(self.reading)),True)

    def test_real_incorrect_choice_cannot_be_certified(self):
        self.assertIs(self.audit(self.entry({"hay_id":False,"hay_trabajos":True})),False)

    def test_missing_batch_or_replaced_inference_outputs_rejected(self):
        for changed in (dict(batch_performance=None),dict(question=self.question),
                        dict(choice=translate(self.options,{"hay_id":True,"hay_trabajos":True}))):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                self.audit(dict(self.entry(self.reading),**changed))
        for change in ({"semantic_prompt":"otra instrucción"}, {"raw_selection":"{}"},
                       {"semantic_readings":{"37":{"hay_id":0,"hay_trabajos":0}}},
                       {"raw_selection":json.dumps({"37":{"hay_id":0,"hay_trabajos":0}})}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.audit(self.entry(self.reading,**change))

    def test_letter_only_historical_attempts_still_supported(self):
        self.assertIsNone(self.audit(dict(question=self.question, batch_performance="{}")))
