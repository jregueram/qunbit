from hashlib import sha256
import json
import unittest

from agents.role_checks import VERSION, exercise
from agents.role_inference import assignment
from agents.role_retry import question
from scripts.verify_role_coverage import checked_role


class RetryAudit(unittest.TestCase):
    def setUp(self):
        role=8
        source={"status":"funcional","metrics":{"max_age_s":4.796,"median_age_s":0.7245}}
        raw=json.dumps(source)
        digest=sha256(raw.encode()).hexdigest()
        sample=exercise(role,source,digest)
        letters="ABC"
        options={letters[(i+1)%3]:sample["choices"][k] for i,k in enumerate(letters)}
        conclusion=sample["choices"][sample["expected"]]
        displayed=next(k for k,value in options.items() if value==conclusion)
        model=assignment(role)["model"]
        self.row=dict(role=role,source_json=raw,fingerprint=digest,source_status="funcional",
                      requested_model=model,actual_model=model,state="completed",grounding="supported",
                      check_version=VERSION,model_choice=displayed,summary=conclusion,started=5,finished=6,
                      skills_supplied='["monitor"]')
        self.entry=dict(actual_model=model,question=question(role,sample),options=json.dumps(options),
                        expected=displayed,choice=displayed,correct=1,started=5,skills='["monitor"]')
        self.assertNotEqual(sample["expected"],displayed)

    def test_rotated_displayed_choice_is_checked_against_original_meaning(self):
        self.assertEqual(checked_role(self.row,[self.entry],{"output": self.row["source_json"]})["role"],8)

    def test_changed_option_prompt_or_claimed_skill_is_rejected(self):
        for changes in ({"options":json.dumps(dict(A="texto nuevo",B="x",C="y"))},
                        {"question":"Una instrucción distinta"}, {"skills":"[]"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                checked_role(self.row,[dict(self.entry,**changes)],None)

    def test_wrong_displayed_choice_still_counts_as_wrong(self):
        wrong = next(k for k in "ABC" if k!=self.entry["expected"])
        with self.assertRaises(ValueError):
            checked_role(dict(self.row,model_choice=wrong),[dict(self.entry,choice=wrong,correct=1)],None)
