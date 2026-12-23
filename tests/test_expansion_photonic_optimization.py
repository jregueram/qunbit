from contextlib import closing
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4
import json
import sqlite3

from engines.quantum import expansion_photonic_optimization as family
from engines.quantum import expansion_photonic_problems as problems
from engines.quantum import expansion_photonic_transport as transport


class ResourceTests(TestCase):
    def test_photonic_limits_are_checked_before_network(self):
        for route in ("quandela-ascella","quandela-belenos","quandela-lucy"):
            p=family.prepare(route,None)
            self.assertFalse(p["hardware_executed"])
            self.assertEqual(p["payload"]["modes"],8)
            self.assertAlmostEqual(sum(p["reference"]["probabilities"]),1)
        with self.assertRaises(ValueError):
            family.prepare("quandela-ascella",{"photons":11,"modes":18})

    def test_weekly_preserves_distribution_and_is_not_automatically_disclosable(self):
        demo=family.prepare("quandela-ascella",None)
        key="a"*64
        source={"spec":demo["payload"]["spec"],"source_hash":key}
        p=family.prepare("quandela-ascella",source)
        self.assertEqual(p["checks"]["source_hash"],key)
        with TemporaryDirectory() as tmp, patch.object(transport,"account") as remote:
            self.assertFalse(family.admission("quandela-ascella",p,Path(tmp),1800000000)["authorized"])
            remote.assert_not_called()
        source["spec"]=dict(source["spec"],probabilities=[.125]*8)
        with self.assertRaises(ValueError):
            family.prepare("quandela-ascella",source)

    def test_both_photonic_chips_share_allowance_and_lucy_has_own_grant(self):
        pools=[family.ROUTES[k]["pool"] for k in ("quandela-ascella","quandela-belenos","quandela-lucy")]
        self.assertEqual(pools[0],pools[1])
        self.assertNotEqual(pools[0],pools[2])
        self.assertEqual(len(set(p["machine"] for p in family.ROUTES.values())),len(family.ROUTES))

    def test_case_select_three_matches_all_binary_assignments(self):
        info=family.prepare("dwave-advantage2",None)
        self.assertEqual(info["payload"]["case_sha256"],"c4ea5e6167753cba91780318bffe25d0a9f756ba114fca8d7cd31add8689b5dc")
        b=info["payload"]; minimum=None; feasible=0
        for sample in product((0,1),repeat=8):
            energy=b["offset"]+sum(x*c for x,c in zip(sample,b["linear"]))+sum(sample[i]*sample[j]*v for i,j,v in b["quadratic"])
            if sum(sample)==3:feasible+=1
            else:self.assertGreater(energy,info["reference"]["optimum"])
            minimum=energy if minimum is None else min(minimum,energy)
        self.assertEqual(feasible,56)
        self.assertEqual(minimum,-18)
        self.assertEqual(info["reference"]["solutions"],[[0,3,4]])

    def test_dirac_return_decoded_concentration_sum_and_cost(self):
        p=family.prepare("qci-dirac3",None)
        result=problems.score_weights(p,[.85,.15])
        self.assertAlmostEqual(result["weights"][0],.57)
        self.assertAlmostEqual(result["regret_chf"],0)
        with self.assertRaises(ValueError):problems.score_weights(p,[1,.1])
        with self.assertRaises(ValueError):problems.score_weights(p,[-.01,1.01])
        self.assertLessEqual(max(problems.score_weights(p,[1,0])["weights"]),.6)

    def test_empty_external_grants_do_not_contact_cloud(self):
        with TemporaryDirectory() as tmp, patch.object(family.grants,"_binding",return_value=None), patch.object(family.grants,"sdk") as sdk:
            for route in family.ROUTES:
                if route in ("quandela-ascella","quandela-belenos"):continue
                info=family.prepare(route,None)
                self.assertFalse(info["hardware_executed"])
                grant=family.admission(route,info,Path(tmp),1800000000)
                self.assertFalse(grant["authorized"])
            sdk.assert_not_called()

    def test_cat_qubit_capacity(self):
        self.assertEqual(family.prepare("alicebob-boson4",{})["payload"]["qubits"],1)
        with self.assertRaises(ValueError):family.prepare("alicebob-boson4",{"qubits":2})

    def test_separate_emulator_and_hardware_quota(self):
        self.assertNotEqual(family.ROUTES["quantinuum-helios"]["pool"],family.ROUTES["quantinuum-helios-emulator"]["pool"])
        self.assertEqual(family.prepare("quantinuum-h2",None)["reference"],{"00":.5,"11":.5})

    def test_incorrect_optical_job_identity_is_rejected(self):
        job=str(uuid4());key="example";res={"idempotency_key":key}
        wrong=dict(job_id=job,platform_name="qpu:belenos",job_name=transport.label(key),status="completed")
        with patch.object(transport,"account"),patch.object(transport,"_get_metadata",return_value=wrong):
            with self.assertRaises(ValueError):
                family.retrieve("quandela-ascella",job,res)

    def test_cancellation_retains_zero_detections_and_provider_duration(self):
        job=str(uuid4());key="example"
        response=dict(job_id=job,platform_name="qpu:belenos",job_name=transport.label(key),
                      status="canceled",duration=14,failure_code="max duration",shots=0)
        with patch.object(transport,"account"),patch.object(transport,"_get_metadata",return_value=response):
            row=family.retrieve("quandela-belenos",job,{"idempotency_key":key})
        self.assertEqual(row["status"],"failed")
        self.assertEqual(row["shots_accepted"],0)
        self.assertEqual(row["result"]["provider_duration_seconds"],14)

    def test_live_opportunity_blocks_explorer_calibration(self):
        with TemporaryDirectory() as tmp:
            d=Path(tmp); db=sqlite3.connect(d/"belenos-live.sqlite3")
            with closing(db),db:
                db.executescript("CREATE TABLE opportunities(input_hash,expires); CREATE TABLE submissions(input_hash,state);")
                db.execute("INSERT INTO opportunities VALUES ('x',12)")
            self.assertTrue(transport.operational_priority(d,11))
            self.assertFalse(transport.operational_priority(d,13))
