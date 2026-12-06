import unittest
from agents.role_checks import VERSION, SPECS, INSUFFICIENT, exercise, materialize


class EvidenceChecks(unittest.TestCase):
    def select(self, role, metrics, seed="source"):
        e=exercise(role,{"status":"funcional","metrics":metrics},seed)
        self.assertEqual(set(e["choices"]),set("ABC"))
        self.assertEqual(e["version"],VERSION)
        for letter in set("ABC")-{e["expected"]}:
            with self.assertRaises(ValueError):
                materialize(e,letter)
        return materialize(e,e["expected"])

    def test_all_40_roles_have_distinct_questions_and_can_abstain(self):
        self.assertEqual(set(SPECS),set(range(1,41)))
        self.assertEqual(len({s[0] for s in SPECS.values()}),40)
        for role in range(1,41):
            with self.subTest(role=role):
                self.assertEqual(self.select(role,{}),INSUFFICIENT)

    def test_free_text_regressions(self):
        self.assertIn("no detectó", self.select(5,{"headlines":10,"positive":0,"negative":0}))
        self.assertIn("no contiene", self.select(5,{"headlines":0,"positive":0,"negative":0}))
        self.assertEqual(self.select(5,{"headlines":0,"positive":2,"negative":0}),INSUFFICIENT)
        self.assertIn("clase 0",self.select(32,{"version":47776,"last_label":0}))
        self.assertIn("clase 1",self.select(32,{"version":47777,"last_label":1}))
        self.assertEqual(self.select(32,{"version":0,"last_label":1}),INSUFFICIENT)
        self.assertIn("positivas",self.select(38,{"paper_fees_chf":.84,"jobs":0}))
        self.assertIn("son cero",self.select(38,{"paper_fees_chf":0,"jobs":5}))
        self.assertEqual(self.select(38,{"paper_fees_chf":float("nan"),"jobs":0}),INSUFFICIENT)

    def test_quantum_queue_route_and_peers(self):
        self.assertIn("no es aplicable",self.select(7,{"allocation":{"hardware":{"applicable":False}}}))
        self.assertEqual(self.select(7,{"allocation":{"hardware":{"applicable":"false"}}}),INSUFFICIENT)
        self.assertIn("entre intermediarios",self.select(18,{"route_count":1}))
        self.assertIn("menor coste",self.select(17,{"selected":"A","unit_cost_chf":{"A":4,"B":3}}))
        self.assertIn("no identifica trabajos",self.select(37,{"next_eligible":None,"status_counts":{}}))
        self.assertIn("difiere",self.select(39,{"source_sha256":"b"*64,"replica_sha256":"a"*64}))

    def test_worker_serialized_observations_and_missing_versus_null(self):
        import json
        row={"status":"funcional","metrics":{"status_counts":{},"next_eligible":None}}
        self.assertEqual(exercise(37,row,"r"),exercise(37,json.dumps(row),"r"))
        del row["metrics"]["next_eligible"]
        ex=exercise(37,row,"r")
        self.assertIsNotNone(ex["evidence"]["next_eligible"])
        self.assertEqual(materialize(ex,ex["expected"]),INSUFFICIENT)

    def test_option_positions_are_stable_and_not_the_same(self):
        args=(38,{"metrics":{"jobs":1,"paper_fees_chf":0.84}})
        self.assertEqual(exercise(*args,"a"),exercise(*args,"a"))
        self.assertEqual({exercise(*args,str(i))["expected"] for i in range(60)},set("ABC"))
        for wrong in ("","A.",None,True):
            with self.assertRaises(ValueError):
                materialize(exercise(*args,"b"),wrong)
