import json
import sqlite3
import unittest
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

from engines.quantum.quandela_photonic import build_photonic_circuit, decode_photonic_counts


class PhotonicResults(unittest.TestCase):
    def test_returned_histogram_is_conserved_with_padding(self):
        histogram = {
            "|0,0,1,0,0,0>": 5,
            (0, 0, 1, 0, 0, 0): 2,
            "|1,0,0,0,0,0>": 4,
            "|0,0,0,0,0,0>": 10,
            "|1,0,0,1,0,0>": 3,
            "|0,0,0,0,2,0>": 1,
            "|0,0,0,0,1,0>": 6,
        }
        self.assertEqual(decode_photonic_counts(histogram, 4, physical_modes=6), {
            "counts": {"10": 7, "00": 4}, "detected": 11,
            "vacuum": 10, "multiple": 4, "outside": 6,
        })

    def test_histogram_requires_integer_frequencies_and_complete_fock_labels(self):
        for histogram in [
            {"|1,0,0,0>": -1}, {"|1,0,0,0>": 1.0}, {"|1,0,0,0>": True},
            {"0001": 1}, {"|1,-1,0,0>": 1}, {"|1,0>": 2}, {(1, True, 0, 0): 3},
        ]:
            with self.subTest(histogram=histogram), self.assertRaises(ValueError):
                decode_photonic_counts(histogram, 4)
        for logical, physical in [(3, 12), (4, 3), (4, 6.5)]:
            with self.assertRaises(ValueError):
                decode_photonic_counts({}, logical, physical_modes=physical)


@unittest.skipUnless(find_spec("perceval") and find_spec("qiskit"),
                     "Requiere Perceval y Qiskit para comparar las dos implementaciones")
class PhotonicCircuit(unittest.TestCase):
    def test_weekly_export_roundtrip_fingerprints_and_exclusive_publication(self):
        from engines.quantum import strategic
        from engines.quantum.quandela_photonic import export_week, load_experiment
        from engines.quantum.tournament import probabilities
        inputs = {"week_end": 0, "source": "fuente-privada"}
        energies = [0.71, -0.5, 0.13, 0.67, -0.72, 0.9, 0.36, 0.23]
        spec = {"energies": energies, "beta": -0.3, "gamma": 0.79,
                "probabilities": probabilities(energies, 3, 0.79, -0.3)}
        specs = {strategic.SYMBOL: spec}
        key = strategic.fingerprint(inputs, specs)
        with TemporaryDirectory() as area:
            base = Path(area)
            with closing(sqlite3.connect(base / "qpu-evidence.sqlite3")) as db, db:
                db.execute(strategic.SCHEMA)
                db.execute("INSERT INTO strategic_proposals VALUES(?,?,?,?,?,?,?)", (
                    key, 0, 7, 11, strategic.WEEK, json.dumps(inputs), json.dumps(specs),
                ))
            out = base / "semana.json"
            proof = export_week(base, out, key, physical_modes=12)
            self.assertEqual(proof["proposal_sha256"], key)
            self.assertLess(proof["max_unitary_error"], 1e-10)
            self.assertNotIn("fuente-privada", out.read_text())
            bundle = json.loads(out.read_bytes())
            circuit, state = load_experiment(bundle)
            self.assertEqual((circuit.m, tuple(state)), (12, (1,) + (0,) * 11))
            for field in ("input_state", "circuit"):
                with self.assertRaisesRegex(ValueError, "Huella"):
                    load_experiment({**bundle, field: bundle[field] + "x"})
            with self.assertRaisesRegex(ValueError, "orden"):
                load_experiment({**bundle, "mode_to_state": list(reversed(bundle["mode_to_state"]))})
            previous = out.read_bytes()
            with self.assertRaises(FileExistsError):
                export_week(base, out)
            self.assertEqual(previous, out.read_bytes())

    def test_every_column_and_one_photon_sampling_match_the_engine(self):
        import numpy as np
        import perceval as pcvl
        from perceval.backends import SLOSBackend
        from qiskit.quantum_info import Operator
        from engines.quantum.ibm_provider import build_circuit

        for logical, physical in [(4, 4), (8, 8), (4, 8), (8, 12)]:
            for beta, gamma in [(-0.49, 0.81), (0.27, -0.53), (0.0, 0.0)]:
                with self.subTest(logical=logical, physical=physical, beta=beta):
                    energies = [0.077 * i * i - (0.63 if i % 2 else -0.13) for i in range(logical)]
                    spec = {"energies": energies, "gamma": gamma, "beta": beta}
                    circuit = build_photonic_circuit(spec, physical_modes=physical)
                    reference = np.eye(physical, dtype=complex)
                    reference[:logical, :logical] = Operator(
                        build_circuit(spec).remove_final_measurements(inplace=False)
                    ).data
                    np.testing.assert_allclose(circuit.compute_unitary(), reference, rtol=0, atol=1e-10)
                    self.assertTrue(all(isinstance(g, (pcvl.BS, pcvl.PS)) for _, g in circuit))
                    backend = SLOSBackend()
                    backend.set_circuit(circuit)
                    backend.set_input_state(pcvl.BasicState([1] + [0] * (physical - 1)))
                    distribution = backend.prob_distribution()
                    observed = [distribution.get(
                        pcvl.BasicState([int(i == mode) for i in range(physical)]), 0
                    ) for mode in range(physical)]
                    np.testing.assert_allclose(observed, abs(reference[:, 0]) ** 2, rtol=0, atol=1e-10)
                    for mode in range(logical):
                        state = pcvl.BasicState([int(i == mode) for i in range(physical)])
                        result = decode_photonic_counts({state: 7}, logical, physical_modes=physical)
                        self.assertEqual(result["counts"], {format(mode, f"0{logical.bit_length()-1}b"): 7})

    def test_refuses_invalid_problem(self):
        for energies, beta in [([1, 2], 0), ([0, 1, 2, True], 0),
                               ([1, 2, 3, 4], float("nan")), ([1e308] * 4, 1)]:
            with self.assertRaises(ValueError):
                build_photonic_circuit({"energies": energies, "gamma": 2.0, "beta": beta})
