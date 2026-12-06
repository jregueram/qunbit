"""Verify the quantum evidence visible to the Qunbit HTTP dashboard and AI team."""

from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend import quantum_dashboard
from engines.quantum import orchestration, team_evidence
from engines.quantum.physical import digest
from engines.quantum.tournament import probabilities
from learning import physical_histograms


class QuantumTeamContext(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.now = 1700000000

    def test_empty_install_uses_labelled_reference_with_no_side_effects(self):
        evidence = team_evidence.for_team(self.directory, self.now)
        self.assertEqual(evidence["status"], "no_current_opportunity")
        self.assertEqual(evidence["physical_learning"]["trained_samples"], 0)
        self.assertFalse(evidence["execution_authority"])
        circuit = evidence["reference_circuit"]
        self.assertFalse(circuit["market_input"])
        self.assertFalse(circuit["physical_job"])
        self.assertEqual((circuit["qubits"], circuit["layers"]), (4, 1))
        self.assertEqual(circuit["simulated_mask"], circuit["classical_mask"])
        payload = {"inventory": [], "as_of": self.now, "opportunity": None}
        self.assertEqual(quantum_dashboard.enrich(payload, self.directory)["reference_circuit"], circuit)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_trained_shadow_model_visible_between_offers(self):
        report = dict(model_version="v", promoted=False, status="entrenado en sombra",
                      receipts=8, trained_samples=6, prospective={"mature": 3},
                      protected_gate=dict(selected="classical", days=2, required_days=20))
        with patch.object(physical_histograms, "status", return_value=report):
            evidence = team_evidence.for_team(self.directory, self.now)
        self.assertEqual(evidence["status"], "no_current_opportunity")
        learning = evidence["physical_learning"]
        self.assertEqual(learning["model"], physical_histograms.MODEL)
        self.assertEqual(learning["model_version"], "v")
        self.assertEqual(learning["trained_samples"], 6)
        self.assertFalse(learning["promoted"])
        self.assertEqual(learning["protected_gate"], report["protected_gate"])

    def test_current_offer_recomputes_its_own_circuit_and_expiry_discards_it(self):
        energies = [1., 0., 2., 3.]
        spec = dict(energies=energies, targets_pct=[0, 1, 2, 3], gamma=.6, beta=.3,
                    model_name="test-circuit",
                    last_close_utc=datetime.fromtimestamp(self.now - 5, timezone.utc).isoformat(),
                    probabilities=probabilities(energies, 2, .6, .3))
        row = (digest(["fixture", "buy", spec]), "fixture", "buy", self.now-1,
               self.now+5, json.dumps(spec))
        with patch.object(orchestration, "current_opportunity", return_value=row):
            evidence = team_evidence.for_team(self.directory, self.now)
            expired = team_evidence.for_team(self.directory, self.now+10)
        self.assertEqual(evidence["status"], "available")
        self.assertNotIn("reference_circuit", evidence)
        self.assertEqual(evidence["data"]["qubits"], 2)
        self.assertEqual([r["origin"] for r in evidence["data"]["local"]],
                         ["classical_exact", "local_statevector"])
        self.assertEqual(evidence["data"]["hardware_receipts"], [])
        self.assertEqual(expired["status"], "unverifiable_input")
        self.assertNotIn("data", expired)
