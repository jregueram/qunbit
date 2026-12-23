"""Isolated checks. No credentials, external service or paper journals."""
import json
import math
import unittest

from scripts import quant19 as q


class QuantumLaboratory(unittest.TestCase):
    def test_qubo_independent_enumeration_and_slack(self):
        for gross,optimum in zip(q.CASES, [(-28,9),(3,0),(-17,5)]):
            self.assertEqual(q.exact(gross), optimum)
            energy, z = min((q.qubo(z,gross),z) for z in range(128))
            self.assertEqual((energy,z&31), optimum)
            self.assertEqual((z&31).bit_count()+(z>>5), 2)
            self.assertGreaterEqual(q.greedy(gross)[0], energy)
            for x in range(32):
                e = min(q.qubo(x|(k<<5),gross) for k in range(4))
                self.assertEqual(e==q.cents(x,gross), x.bit_count()<=2)
        with self.assertRaises(ValueError):
            q.qubo(128,q.CASES[0])

    def test_mixer_invariants(self):
        energies = [q.qubo(z,q.CASES[0]) for z in range(128)]
        for gamma,beta in ((0,.7),(1.,0.)):
            p = q.state_probabilities(energies,gamma,beta)
            self.assertTrue(all(math.isclose(v,1/128) for v in p))
        p = q.state_probabilities(energies,.5,.3927)
        self.assertAlmostEqual(sum(p),1.)
        self.assertGreater(max(p),1/128)
        with self.assertRaises(ValueError):
            q.state_probabilities([],0,0)

    def test_simulation_is_reproducible_and_not_a_provider(self):
        for g in q.CASES:
            sol,record = q.simulated(g,q.SEED)
            self.assertEqual((sol,record),q.simulated(g,q.SEED))
            self.assertEqual(sum(record["histogram"].values()),512)
            self.assertIsNone(record["provider"])
            self.assertLessEqual(sol[1].bit_count(),2)
            self.assertGreaterEqual(sol[0],q.exact(g)[0])

    def test_overlap_is_not_independent(self):
        self.assertIsNone(q.resample([(1,i) for i in range(500)])["interval"])
        self.assertEqual(q.resample([(7200*i,1.) for i in range(8)])["interval"],[1.,1.])

    def test_replay_job_fail_closed_and_local_fallback(self):
        from backend import compute_orchestrator as orch,compute_lab
        from scripts import risk_kernel as risk
        payload = dict(task="regime",rows=list(range(96)))
        result = risk.solve(payload)
        job = dict(id="job",kind=risk.KIND,worker="w1",state="completed",created=1,finished=3,
                   expires=11,lease_until=6,payload=json.dumps(payload),result=json.dumps(result))
        receipt = dict(validation="verified",job="job",kind=risk.KIND,worker="w1",assigned=2,started=2.2,
                       ended=2.9,finished=3,at=4,sha=orch.proof(job),receipt_sha=orch.proof(job),
                       input_sha=orch.digest(payload),result=job["result"],consumer="regime",
                       feature=orch.encode(compute_lab.transform(risk.KIND,payload,result)),
                       usage=json.dumps(dict(cpu_us=17)))
        verified = q.replay_worker(receipt,job)
        self.assertTrue(verified["identical_local"])
        self.assertFalse(verified["order_authority"])
        for mutation in (dict(at=2),dict(receipt_sha="bad"),dict(job="other"),
                         dict(feature="{}"),dict(validation="rejected")):
            with self.assertRaises(ValueError):
                q.replay_worker({**receipt,**mutation},job)
        with self.assertRaises(ValueError):
            q.replay_worker(receipt,dict(job,expires=3))
        with self.assertRaises(ValueError):
            q.replay_worker(receipt,None)

