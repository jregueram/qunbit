import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from engines.quantum import orchestration as o


class OrchestrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.spec = dict(energies=[1, 0, 3, 2], targets_pct=[0, 5, 50, 100],
                         gamma=1, beta=0.25, last_close_utc="1970-01-01T00:16:40Z",
                         hash="test-market")
        self.spec["probabilities"] = o.probabilities(self.spec["energies"], 2, 1, 0.25)

    def record(self):
        return (o.digest(["BTC", "buy", self.spec]), "BTC", "buy", 1000, 1250, json.dumps(self.spec))

    def test_local_routes_have_zero_external_cost_and_no_physical_weight(self):
        result = o.compare(self.directory, self.record(), None, 1001)
        self.assertEqual([x["origin"] for x in result["local"]], ["classical_exact", "local_statevector"])
        self.assertEqual(result["local"][0]["target_pct"], 5)
        self.assertEqual(len(result["quorum"]["missing"]), 4)
        self.assertIsNone(result["physical_bound_pct"])
        self.assertEqual(result["local_external_cost_eur"], 0)

    def test_local_fallback(self):
        with patch.object(o, "local_decisions", side_effect=RuntimeError("unavailable")):
            result = o.compare(self.directory, self.record(), None, 1001)
        self.assertEqual(result["simulation_status"], "unavailable")
        self.assertEqual(len(result["local"]), 1)

    def test_circuit_tampering_and_expiration(self):
        record = self.record()
        for when in (999, 1250):
            with self.assertRaises(ValueError):
                o.compare(self.directory, record, None, when)
        self.spec["probabilities"].reverse()
        with self.assertRaises(ValueError):
            o.compare(self.directory, self.record(), None, 1001)

    def test_ibm_receipt_bound_to_exact_input(self):
        reading = dict(job_id="test-job", physical=True, backend="test-backend", known_at=1001,
                       valid_assets={"BTC":dict(expires=1250,target_pct=5)}, shots=32,
                       asset_spec_hashes={"BTC":"mismatch"})
        physical = SimpleNamespace(accepted_job=lambda *args: "test-job", results={"example":reading})
        compare=lambda: o.compare(self.directory, self.record(), physical, 1002)
        self.assertFalse(compare()["hardware_receipts"])
        reading["asset_spec_hashes"]["BTC"]=o.digest(self.spec)
        self.assertEqual(compare()["quorum"]["received"],["IBM Quantum"])
        self.assertEqual(compare()["physical_bound_pct"],5)

    def test_extension_registry_binds_only_current_host_job(self):
        from extensions.hybrid.qunbit_extension.providers import provider_status
        row=dict(provider="IBM Quantum", adapter="physical_jobs", runtime_package_files=True)
        proof=dict(provider="IBM Quantum",job_id="test",received=1002,expires=1004)
        sample=dict(schema="qunbit.quantum.orchestration.v1", as_of=1002, inventory=[row],
                    opportunity=dict(created=1000,expires=1100,input_hash="a"*64,hardware_receipts=[proof]))
        self.assertEqual(provider_status(host_snapshot=sample,now=1003)["ibm_quantum"]["host_evidence"]["current_physical_job"],"test")
        self.assertIsNone(provider_status(host_snapshot=sample,now=1004)["ibm_quantum"]["host_evidence"]["current_physical_job"])
        self.assertNotIn("host_evidence",provider_status(host_snapshot=sample,now=1300)["ibm_quantum"])
