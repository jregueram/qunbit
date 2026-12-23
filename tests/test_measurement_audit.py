"""Replay typed specialist readings independently of their displayed option letters."""
from hashlib import sha256
import json
import unittest

from agents.role_checks import VERSION, exercise
from agents.role_inference import assignment
from agents.role_measurement import MODE, prompt, translate
from agents.role_retry import accepted_questions, question
from scripts.verify_role_coverage import checked_measurement_attempt, checked_role


class MeasurementReceiptAudit(unittest.TestCase):
    def fixture(self, role, metrics, reading, retry=False):
        raw = json.dumps(dict(native_specialist=True, status="funcional", metrics=metrics))
        digest = sha256(raw.encode()).hexdigest()
        sample = exercise(role, raw, digest)
        options = sample["choices"]
        base = sample["question"]
        if retry:
            options = {letter:options["BCA"[i]] for i,letter in enumerate("ABC")}
            base = question(role, sample)
        expected = sample["choices"][sample["expected"]]
        right = next(key for key, text in options.items() if text == expected)
        selected = translate(role, options, reading)
        model = assignment(role)["model"]
        row = dict(role=role, source_json=raw, fingerprint=digest, source_status="funcional",
                   requested_model=model, actual_model=model, state="completed", grounding="supported",
                   check_version=VERSION, model_choice=selected, summary=expected, started=5, finished=6,
                   skills_supplied='[]')
        observation = {str(role):reading}
        batch = dict(selection_mode=MODE, semantic_prompt=prompt(role), semantic_readings=observation,
                     raw_selection=json.dumps(observation))
        entry = dict(actual_model=model, question=base+"\n"+prompt(role), options=json.dumps(options),
                     expected=right, choice=selected, correct=int(selected==right), started=5,
                     skills='[]', batch_performance=json.dumps(batch))
        return row,entry,sample,options,batch

    def test_all_measurements_with_original_and_rotated_choices(self):
        measurements = [
            (7,dict(physical_sample=3,accepted_timely=n),word)
            for n,word in ((3,"varios"), (1,"uno"), (0,"cero"))
        ] + [
            (8,dict(max_age_s=m,median_age_s=2.0),word)
            for m,word in ((2.000001,"mayor"),(1.999999,"menor"),(2.0,"igual"))
        ]
        for role, metrics, word in measurements:
            for retry in (False,True):
                with self.subTest(role=role,reading=word,retry=retry):
                    row,entry,sample,options,_ = self.fixture(role,metrics,word,retry)
                    self.assertTrue(checked_measurement_attempt(role,entry,options,sample,
                                                               accepted_questions(role,sample)))
                    self.assertEqual(checked_role(row,[entry],None)["role"],role)

    def test_incorrect_measurement_cannot_be_certified(self):
        for role, metrics, wrong in ((7,dict(physical_sample=3, accepted_timely=0),"uno"),
                                     (8,dict(max_age_s=3,median_age_s=2),"igual")):
            row,entry,sample,options,_ = self.fixture(role,metrics,wrong,True)
            self.assertFalse(checked_measurement_attempt(role,entry,options,sample,accepted_questions(role,sample)))
            self.assertIsNone(checked_role(dict(row,state="retrying",grounding="contradicted"),[entry],None))
            with self.assertRaises(ValueError):
                checked_role(row,[dict(entry,correct=1)],None)
            with self.assertRaises(ValueError):
                checked_role(dict(row, model_choice=entry["expected"]),
                             [dict(entry, choice=entry["expected"], correct=1)],None)

    def test_prompt_receipt_raw_output_and_reading_must_agree(self):
        row,entry,sample,options,batch = self.fixture(7,dict(physical_sample=3,accepted_timely=1),"uno")
        for changes in ({"batch_performance":None}, {"question":sample["question"]},
                        {"question":"Otra pregunta\n"+prompt(7)}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                checked_role(row,[dict(entry,**changes)],None)
        for changes in ({"selection_mode":"letters"}, {"semantic_prompt":prompt(8)},
                        {"semantic_readings":{"7":"varios"}}, {"raw_selection":'{"8":"uno"}'},
                        {"raw_selection":'{"7":"uno","8":"mayor"}'}, {"raw_selection":'{"7":1}'},
                        {"raw_selection":'{"7":"varios","7":"uno"}'}, {"raw_selection":'["uno"]'},
                        {"raw_selection":'{"7":"maybe"}',"semantic_readings":{"7":"maybe"}},
                        {"raw_selection":'{"7":"varios"}',"semantic_readings":{"7":"varios"}}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                bad = dict(entry,batch_performance=json.dumps(dict(batch,**changes)))
                checked_role(row,[bad],None)
        for invalid in ({}, {"accepted_timely":True}, {"accepted_timely":-1}):
            with self.assertRaises(ValueError):
                checked_measurement_attempt(7,entry,options,dict(sample,evidence=invalid),(sample["question"],))

    def test_historical_letters_and_unsupported_input(self):
        for role, metrics, word in ((7,dict(physical_sample=3,accepted_timely=0),"cero"),
                                     (8,dict(max_age_s=1,median_age_s=1),"igual")):
            row,entry,sample,options,_ = self.fixture(role,metrics,word)
            original = dict(entry, question=sample["question"])
            del original["batch_performance"]
            self.assertIsNone(checked_measurement_attempt(role,original,options,sample,(sample["question"],)))
            self.assertEqual(checked_role(row,[original],None)["choice"],entry["choice"])
        legacy = exercise(7, {"status":"funcional","metrics":{"allocation":{"hardware":{"applicable":True}}}}, "old")
        _,entry,_,_,_ = self.fixture(7,dict(physical_sample=1,accepted_timely=1),"uno")
        with self.assertRaises(ValueError):
            checked_measurement_attempt(7,dict(entry,question=legacy["question"]+"\n"+prompt(7)),
                                        legacy["choices"],legacy,(legacy["question"],))
