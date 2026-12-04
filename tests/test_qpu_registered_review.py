import unittest

from market_replay.qpu_review import DAY, END, FROZEN_POLICY, FROZEN_SOURCE, START, RegisteredReview

FROZEN = dict(study_source_hash=FROZEN_SOURCE, study_policy=FROZEN_POLICY)


class PhysicalReview(unittest.TestCase):
    def test_waits_until_fixed_date_and_does_not_count_shots_as_jobs(self):
        study = RegisteredReview()
        for i in range(25):
            at = START + 2 * DAY + i
            self.assertTrue(study.observe_decision(START + DAY, at, at + 360, END, FROZEN))
            study.record("one_job", START + DAY, at, at + 360, (10000, 0, 100, 0, 0, 1))
        study.observe_decision(START + 3 * DAY, START + 3 * DAY, START + 3 * DAY + 360, END, FROZEN)
        self.assertFalse(study.observe_decision(at, at, at + 360, END, {**FROZEN, "study_source_hash": "different"}))
        study.record("past", START - 1, START + 1, START + 300, (10000, 0, 100, 0, 0, 1))
        study.record("late", END - 20, END - 10, END + 1, (10000, 0, 100, 0, 0, 1))
        self.assertEqual(study.result(END - 1)["estado"], "observacion")
        observed = study.result(END)
        self.assertEqual((observed["pares"], observed["trabajos"], observed["dias_por_recepcion"]), (25, 1, 1))
        self.assertEqual(observed["estado"], "muestra_insuficiente")
        self.assertEqual(observed["sin_valoracion"], 1)
        self.assertEqual(observed["otras_versiones_o_configuraciones"], 1)

    def test_conditional_excess_uses_same_capital_and_absolute_net_requirement(self):
        study = RegisteredReview()
        for i in range(25):
            at = START + (3 * i + 1) * DAY
            study.observe_decision(at, at, at + 300, END, FROZEN)
            study.record(str(i), at, at, at + 300, (10000, -200, -100, 0, 0, 1))
        report = study.result(END)
        self.assertEqual(report["exceso_ponderado_pb"], 100)
        self.assertEqual(report["resultado_fisico_medio_chf"], -1)
        self.assertEqual(report["intervalos_95_pb_por_bloque_dias"], {"7": [100, 100], "14": [100, 100]})
        self.assertEqual(report["estado"], "criterio_economico_no_superado")
