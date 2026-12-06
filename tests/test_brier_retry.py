
import unittest
from agents.role_retry import question, accepted_questions
from agents.role_checks import SPECS
class BrierRetry(unittest.TestCase):
    def test_exact_numeric_values_for_all_relations(self):
        for a,b,first,second in [
          (0.24165810915462763,0.25,"0.24165810915462763","0.25000000000000000"),
          (0.25,0.24165810915462763,"0.25000000000000000","0.24165810915462763"),
          (0.25,0.25,"0.25","0.25"),
          (1e-8,0.25,"0.00000001","0.25000000")]:
            sample={"question":SPECS[30][0],"evidence":{"mean_brier":a,"baseline_brier":b},"expected":"OCULTO"}
            prompt=question(30,sample)
            self.assertIn("modelo: "+first,prompt)
            self.assertIn("fija: "+second,prompt)
            self.assertNotIn("OCULTO",prompt)
            self.assertTrue(prompt.endswith(sample["question"]))
            self.assertIn("Revisa los datos y sus unidades. "+sample["question"],accepted_questions(30,sample))
    def test_missing_and_nonfinite_data_not_fabricated(self):
        for evidence in ({},{"mean_brier":None,"baseline_brier":0.25},{"mean_brier":True,"baseline_brier":0.25},{"mean_brier":float("nan"),"baseline_brier":0.25}):
            self.assertEqual(question(30,{"question":"Q","evidence":evidence}),"Revisa los datos y sus unidades. Q")
