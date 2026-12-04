from importlib.util import find_spec
from math import tau
from random import Random
from unittest import TestCase, skipUnless

from engines.quantum.ibm_provider import (
    PhysicalCircuits, build_circuit, parameterized_circuit, phase_angles,
)


@skipUnless(find_spec("qiskit"), "Requiere el perfil QPU")
class CircuitParity(TestCase):
    def test_global_phase_compiles_without_entanglers_only_within_the_error_bound(self):
        from qiskit.providers.fake_provider import GenericBackendV2
        from market_replay.qpu_compile_audit import ideal_unitary, native_metrics

        for bits in (2, 3):
            backend = GenericBackendV2(bits, seed=1900)
            binder = PhysicalCircuits(backend)
            for gamma, negligible in [(tau, True), (7e-15, True),
                                       (2e-14, False), (tau + 1e-10, False), (0.25, False)]:
                # The phase on the all-ones state requires a multi-qubit interaction.
                spec = dict(energies=[10.0] * ((1 << bits) - 1) + [11.0], gamma=gamma, beta=0.25)
                with self.subTest(bits=bits, gamma=gamma):
                    isa = binder.bind(spec)
                    metrics = native_metrics(isa, backend.target, ideal_unitary(spec), bits)
                    self.assertLess(metrics["unitary_max_error"], 1.5e-14)
                    self.assertEqual(metrics["two_qubit"] == 0, negligible)

    def test_equivalent_unitaries_for_both_exposure_models_and_angle_wrapping(self):
        from qiskit.quantum_info import Operator

        rng = Random(5401)
        for bits in (2, 3):
            template, angles, mixer = parameterized_circuit(bits)
            self.assertEqual(template.count_ops()["cx"], (1 << bits) - 2)
            for gamma in (0, -0.5, 1.324, 8.18):
                spec = dict(energies=[rng.uniform(-1, 2) for _ in range(1 << bits)],
                            gamma=gamma, beta=rng.uniform(-1, 1))
                bindings = dict(zip(angles, phase_angles(spec), strict=True))
                bound = template.assign_parameters({**bindings, mixer: 2 * spec["beta"]})
                legacy = build_circuit(spec)
                self.assertTrue(Operator(bound.remove_final_measurements(inplace=False)).equiv(
                    Operator(legacy.remove_final_measurements(inplace=False)), atol=1e-12
                ))

    def test_reuses_compiled_layout_for_dense_inputs_and_keeps_sparse_circuit_small(self):
        from qiskit.providers.fake_provider import GenericBackendV2

        binder = PhysicalCircuits(GenericBackendV2(3, seed=1900))
        rng = Random(336)
        for n in (4, 8, 8):
            spec = dict(energies=[rng.random() for _ in range(n)], gamma=2.1, beta=0.37)
            compiled = binder.bind(spec)
            self.assertEqual(compiled.num_parameters, 0)
            self.assertEqual(compiled.num_clbits, n.bit_length() - 1)
        self.assertEqual(set(binder.templates), {2, 3})
        flat = binder.bind(dict(energies=[1.0] * 8, gamma=1, beta=.37))
        self.assertFalse(any(g.operation.num_qubits == 2 for g in flat.data))
