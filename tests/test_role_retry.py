import unittest
from agents.role_retry import accepted_questions, question


class RetryPresentation(unittest.TestCase):
    def test_numeric_fields_are_not_sorted_or_rewritten_to_signal_the_answer(self):
        cases = [(8,{"max_age_s":1.125,"median_age_s":5.75}),
                 (9,{"post_gap_equity_chf":3.5,"post_gap_maintenance_chf":4.125})]
        for role, metrics in cases:
            text = question(role, {"question":"Identifica la relación.","evidence":metrics,"expected":"SECRETO"})
            self.assertTrue(text.endswith("Identifica la relación."))
            self.assertNotIn("SECRETO",text)
            for number in metrics.values():
                self.assertIn(str(number),text)

    def test_queue_shows_both_counts_without_suggesting_a_letter(self):
        fixtures = [(None, {}, "null", 0, 0),
                    (None, {"waiting":4, "paused":1}, "null", 2, 5),
                    ("identificado", {"ready":3}, "identificado", 1, 3),
                    (None, {"complete":0}, "null", 1, 0)]
        for eligible,counts,identity,categories,jobs in fixtures:
            evidence={"next_eligible":eligible,"status_counts":counts}
            text=question(37,{"question":"Lee la cola.","evidence":evidence,"expected":"OCULTO"})
            self.assertIn("vale "+identity,text)
            self.assertIn(f"contiene {categories} categorías",text)
            self.assertIn(f"es {jobs}.",text)
            self.assertNotIn("OCULTO",text)
            self.assertNotIn("opción ",text)

    def test_missing_counts_are_not_reported_as_zero(self):
        prompt=question(37,{"question":"Lee la cola.","evidence":{"next_eligible":None}})
        self.assertNotIn("0 categorías",prompt)

    def test_all_queue_presentations_are_replayable(self):
        sample={"question":"¿Hay un trabajo?", "evidence":{"next_eligible":None,"status_counts":{}}}
        forms = accepted_questions(37,sample)
        self.assertEqual(len(forms),4)
        self.assertEqual(forms[0],sample["question"])
        self.assertTrue(forms[1].startswith("Revisa los datos"))
        self.assertTrue(forms[2].startswith("Lee los campos por separado"))
        self.assertEqual(forms[3],question(37,sample))
