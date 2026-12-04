"""Independent circuit identities, mathematical certificates and causal checks."""
import json
import unittest
from itertools import product

import numpy as np

from qunbit_extension import quantum as q


class CircuitTests(unittest.TestCase):
    def test_gate_and_bit_order(self):
        state = q.apply_gate(q.zero_state(3), q.rx(np.pi), 0)
        self.assertAlmostEqual(abs(state[4]) ** 2, 1)
        self.assertAlmostEqual(abs(state[1]) ** 2, 0)
        np.testing.assert_array_equal(q.basis_bits(2), [[0, 0], [0, 1], [1, 0], [1, 1]])

    def test_bell_state_and_entropy(self):
        h = np.array([[1, 1], [1, -1]]) / np.sqrt(2)
        state = q.apply_cnot(q.apply_gate(q.zero_state(2), h, 0), 0, 1)
        np.testing.assert_allclose(np.abs(state) ** 2, [0.5, 0, 0, 0.5], atol=1e-12)
        self.assertAlmostEqual(q.state_diagnostics(state)["half_register_entropy_bits"], 1)
        self.assertEqual(set(q.sample_counts(state, shots=1000)), {"00", "11"})

    def test_pauli_y_sign(self):
        state = np.array([1, 1j]) / np.sqrt(2)
        observables = q.state_diagnostics(state)["observables_z_x_y_zz"]
        np.testing.assert_allclose(observables, [0, 0, 1], atol=1e-12)

    def test_gate_validation_and_resource_cap(self):
        for n in (0, 13, True, 2.5):
            with self.assertRaises(ValueError):
                q.zero_state(n)
        with self.assertRaises(ValueError):
            q.apply_gate([1, 0], [[1, 1], [0, 1]], 0)
        with self.assertRaises(ValueError):
            q.apply_cnot(q.zero_state(2), 1, 1)
        with self.assertRaises(ValueError):
            q.state_diagnostics([1, 1])

    def test_ideal_and_declared_noise(self):
        state = q.zero_state(2)
        self.assertEqual(q.sample_counts(state, shots=100, readout_error=1), {"11": 100})
        counts = q.sample_counts(state, shots=40000, depolarizing=1, seed=3)
        self.assertEqual(sum(counts.values()), 40000)
        for count in counts.values():
            self.assertLess(abs(count / 40000 - 0.25), 0.02)

    def test_readout_inverse_independent_known_distribution(self):
        # Independent 10% flips applied analytically to the all-zero basis state.
        result = q.mitigate_readout({"00": 8100, "01": 900, "10": 900, "11": 100}, 0.1)
        np.testing.assert_allclose(result["probabilities"], [1, 0, 0, 0], atol=1e-12)
        self.assertFalse(result["physical_calibration_performed"])
        with self.assertRaises(ValueError):
            q.mitigate_readout({"0": 10}, 0.5)

    def test_qaoa_zero_cost_or_mixer_is_uniform(self):
        e = [0.2, -1.0, 0.3, 2.0]
        np.testing.assert_allclose(q.qaoa_distribution(e, 2, 0, 1.1), np.ones(4) / 4, atol=1e-12)
        np.testing.assert_allclose(q.qaoa_distribution(e, 2, 1.1, 0), np.ones(4) / 4, atol=1e-12)

    def test_qaoa_matches_independent_dense_matrix_exponential(self):
        from scipy.linalg import expm
        n = 3
        energies = np.array([0.2, 1, -0.3, 2, 1.5, -1, 0.4, 0.8])
        x = np.array([[0, 1], [1, 0]])
        eye = np.eye(2)
        mixer = np.kron(np.kron(x, eye), eye) + np.kron(np.kron(eye, x), eye) + np.kron(np.kron(eye, eye), x)
        state = expm(-0.23j * mixer) @ (np.exp(-0.71j * energies) / np.sqrt(8))
        np.testing.assert_allclose(q.qaoa_distribution(energies, n, 0.71, 0.23), np.abs(state) ** 2, atol=1e-12)

    def test_matrix_product_state_roundtrip_and_truncation(self):
        rng = np.random.default_rng(3)
        state = rng.normal(size=32) + 1j * rng.normal(size=32)
        state /= np.linalg.norm(state)
        compressed = q.statevector_to_mps(state)
        np.testing.assert_allclose(q.mps_to_statevector(compressed["tensors"]), state, atol=1e-12)
        ghz = np.zeros(8, dtype=complex)
        ghz[[0, 7]] = 1 / np.sqrt(2)
        approximate = q.statevector_to_mps(ghz, max_bond=1)
        self.assertAlmostEqual(approximate["discarded_squared_weight"], 0.5)
        self.assertAlmostEqual(np.linalg.norm(q.mps_to_statevector(approximate["tensors"])) ** 2, 0.5)


class OptimizationTests(unittest.TestCase):
    def test_qubo_ising_identity_all_bitstrings(self):
        rng = np.random.default_rng(4)
        for n in (1, 2, 5):
            # Include asymmetric/triangular conventions as well as diagonal terms.
            matrix = rng.normal(size=(n, n))
            converted = q.qubo_to_ising(matrix)
            for bitstring in product([0, 1], repeat=n):
                bits = np.asarray(bitstring)
                self.assertAlmostEqual(float(bits @ matrix @ bits), q.ising_energy(1 - 2 * bits, converted["h"], converted["J"], converted["offset"]), places=11)

    def test_exact_known_two_asset_objective(self):
        result = q.solve_qubo([[-3, 2], [2, -2]], method="exact")
        self.assertEqual(result["x"], [1, 0])
        self.assertEqual(result["energy"], -3)
        self.assertTrue(result["optimality_proven"])
        self.assertFalse(result["physical_qpu"])

    def test_variational_and_classical_methods_report_real_candidate_energy(self):
        matrix = np.array([[-1.2, 0.4, 0.1], [0.4, -0.8, 0.5], [0.1, 0.5, -0.4]])
        exact = q.solve_qubo(matrix, method="exact")["energy"]
        for method in ("qaoa", "vqe", "annealing"):
            result = q.solve_qubo(matrix, method=method, seed=4, maxiter=50, shots=500)
            x = np.array(result["x"])
            self.assertAlmostEqual(result["energy"], x @ matrix @ x)
            self.assertGreaterEqual(result["energy"], exact - 1e-12)
            self.assertFalse(result["optimality_proven"])
            self.assertFalse(result["quantum_speedup_demonstrated"])
            json.dumps(result, allow_nan=False)
            if method != "annealing":
                self.assertGreaterEqual(result["expected_energy"], exact - 1e-12)
                self.assertGreater(result["selected_probability"], 0)
                self.assertIn("sampled", result["selection"])
            else:
                self.assertEqual(result["algorithm_class"], "classical")

    def test_seeded_solver_reproducibility(self):
        matrix = [[-1, 0.3], [0.3, -0.2]]
        a = q.solve_qubo(matrix, method="qaoa", seed=5, maxiter=25)
        b = q.solve_qubo(matrix, method="qaoa", seed=5, maxiter=25)
        self.assertEqual(a, b)

    def test_malformed_objectives_rejected(self):
        for matrix in ([[1, 2]], [[np.nan]], [[1e308]], np.eye(13)):
            with self.assertRaises(ValueError):
                q.solve_qubo(matrix)
        with self.assertRaises(ValueError):
            q.solve_qubo([[1]], method="qpu")
        with self.assertRaises(ValueError):
            q.solve_qubo(np.eye(4), method="vqe", maxiter=5)

    def test_mis_safe_reductions_equal_bruteforce_random_graphs(self):
        rng = np.random.default_rng(7)
        for n in range(2, 9):
            for _ in range(4):
                upper = np.triu(rng.random((n, n)) < 0.4, 1)
                adjacency = (upper | upper.T).astype(int)
                maximum = max(sum(bits) for bits in product([0, 1], repeat=n)
                              if np.asarray(bits) @ adjacency @ np.asarray(bits) == 0)
                result = q.solve_mis(adjacency, method="exact")
                self.assertEqual(result["size"], maximum)
                self.assertTrue(result["independent"])
                self.assertTrue(result["optimality_proven"])

    def test_mis_heuristic_independence_and_explicit_limit(self):
        adjacency = np.zeros((5, 5), dtype=int)
        for i in range(5):
            adjacency[i, (i + 1) % 5] = adjacency[(i + 1) % 5, i] = 1
        result = q.solve_mis(adjacency, method="qaoa", maxiter=30, shots=100)
        self.assertTrue(result["independent"])
        self.assertFalse(result["optimality_proven"])
        large_cycle = np.zeros((13, 13), dtype=int)
        for i in range(13):
            large_cycle[i, (i + 1) % 13] = large_cycle[(i + 1) % 13, i] = 1
        with self.assertRaises(ValueError):
            q.solve_mis(large_cycle)


class FeatureAndLearningTests(unittest.TestCase):
    def setUp(self):
        self.x = np.random.default_rng(3).normal(size=(12, 3))

    def test_feature_dimensions_normalization_and_repeatability(self):
        states = q.feature_states(self.x, n_qubits=3)
        np.testing.assert_allclose(np.sum(np.abs(states) ** 2, axis=1), 1, atol=1e-12)
        features = q.feature_transform(self.x, n_qubits=3)
        self.assertEqual(features.shape, (12, 11))
        self.assertLessEqual(np.max(np.abs(features)), 1 + 1e-12)
        np.testing.assert_array_equal(features, q.feature_transform(self.x, n_qubits=3))

    def test_fidelity_and_projected_kernels_are_psd(self):
        for kind in ("fidelity", "projected"):
            kernel = q.quantum_kernel(self.x, n_qubits=3, kind=kind)
            np.testing.assert_allclose(kernel, kernel.T, atol=1e-12)
            np.testing.assert_allclose(np.diag(kernel), 1, atol=1e-12)
            self.assertGreater(np.linalg.eigvalsh(kernel).min(), -1e-10)
            cross = q.quantum_kernel(self.x[:3], self.x, n_qubits=3, kind=kind)
            np.testing.assert_allclose(cross, kernel[:3], atol=1e-12)

    def test_hyperbolic_embedding_stays_in_open_ball(self):
        embedded = q.hyperbolic_embedding([[0, 0], [1, 2], [100, -100], [1e308, 1e308]], curvature=4)
        np.testing.assert_array_equal(embedded[0], [0, 0])
        self.assertTrue(np.isfinite(embedded).all())
        self.assertTrue(np.all(np.linalg.norm(embedded, axis=1) < 0.5))

    def test_reservoir_prefix_causality_memory_and_readout(self):
        model = q.QuantumReservoir(n_qubits=2, seed=1)
        first = model.transform(self.x[:6])
        full = model.transform(self.x)
        np.testing.assert_allclose(first, full[:6], atol=1e-12)
        changed = self.x.copy()
        changed[0] += 4
        alternate = model.transform(changed)
        self.assertGreater(np.linalg.norm(alternate[1] - full[1]), 1e-5)
        target = np.sin(self.x[:, 0])
        model.fit_readout(self.x, target)
        prediction = model.predict(self.x)
        self.assertEqual(prediction.shape, target.shape)
        self.assertLess(np.mean((prediction - target) ** 2), np.var(target))

    def test_recurrent_chunk_equivalence(self):
        for model in (q.QuantumReservoir(2), q.QuantumLSTMFeatures(2)):
            full = model.transform(self.x)
            a = model.transform(self.x[:6])
            b = model.transform(self.x[6:], reset=False)
            np.testing.assert_allclose(np.vstack([a, b]), full, atol=1e-12)

    def test_quantum_lstm_declared_fixed_gate_features_and_trainable_readout(self):
        model = q.QuantumLSTMFeatures(n_qubits=2, seed=4)
        parameters = model.parameters.copy()
        model.fit_readout(self.x, self.x[:, 0])
        self.assertEqual(model.predict(self.x).shape, (12,))
        np.testing.assert_array_equal(parameters, model.parameters)
        self.assertEqual(q.feature_transform(self.x, method="qlstm", n_qubits=2).shape, (12, 2))

    def test_vqc_training_updates_loss_and_preserves_training_scaler(self):
        x = np.linspace(-2, 2, 20).reshape(-1, 1)
        y = (x[:, 0] > 0).astype(int)
        model = q.VariationalQuantumClassifier(n_qubits=2, layers=1, seed=3, maxiter=80).fit(x, y)
        self.assertLess(model.training_report["final_loss"], model.training_report["initial_loss"] - 1e-4)
        original_mean = model.mean_.copy()
        probabilities = model.predict_proba([[100], [-100]])
        np.testing.assert_allclose(probabilities.sum(1), 1)
        np.testing.assert_array_equal(model.mean_, original_mean)
        self.assertGreaterEqual(np.mean(model.predict(x) == y), 0.75)

    def test_reinforce_update_increases_rewarded_action_probability(self):
        policy = q.QuantumPolicy(2, 2, n_qubits=2, seed=4)
        state = [0.2, -0.3]
        before = policy.probabilities(state)[0]
        report = policy.update([state], [0], [1], learning_rate=0.01)
        after = policy.probabilities(state)[0]
        self.assertGreater(after, before)
        self.assertGreater(report["parameter_change_norm"], 0)
        self.assertIn(policy.act(state), [0, 1])
        with self.assertRaises(ValueError):
            policy.update([state], [2], [1])


class AmplitudeAndQSPTests(unittest.TestCase):
    def test_canonical_qae_grid_exactness_and_extremes(self):
        for amplitude in (0, 0.5, 1, np.sin(np.pi / 8) ** 2):
            result = q.quantum_amplitude_estimation(amplitude, estimation_qubits=3, shots=5000, seed=4)
            self.assertAlmostEqual(result["estimate"], amplitude, places=12)
            self.assertAlmostEqual(sum(result["probabilities"]), 1)
            self.assertEqual(sum(result["counts"]), 5000)
            self.assertFalse(result["quantum_speedup_demonstrated"])

    def test_qae_off_grid_accuracy_and_expectation_loading_disclosure(self):
        result = q.quantum_amplitude_estimation(0.37, estimation_qubits=8, shots=10000, seed=3)
        self.assertLess(result["absolute_error"], 0.01)
        expected = q.quantum_expectation([-2, 6], [0.5, 0.5], estimation_qubits=3)
        self.assertAlmostEqual(expected["expectation_estimate"], 2)
        self.assertEqual(expected["exact_classical_expectation"], 2)
        self.assertIn("classical", expected["loading"])

    def test_qae_rejects_impossible_probabilities(self):
        for amplitude in (-0.1, 1.1, np.nan):
            with self.assertRaises(ValueError):
                q.quantum_amplitude_estimation(amplitude)
        with self.assertRaises(ValueError):
            q.quantum_expectation([0, 1], [0.5, 0.5000005])

    def test_qsp_zero_phases_give_chebyshev_polynomial(self):
        for degree in (0, 1, 2, 5):
            for x in (-1, -0.3, 0.25, 1):
                result = q.quantum_signal_processing(x, [0] * (degree + 1))
                expected = np.cos(degree * np.arccos(x))
                self.assertAlmostEqual(result["amplitude_zero"][0], expected, places=12)
                self.assertAlmostEqual(result["amplitude_zero"][1], 0, places=12)

    def test_qsp_arbitrary_phase_sequence_is_unitary(self):
        result = q.quantum_signal_processing(0.3, [0.2, -0.4, 0.7, 1.0])
        pairs = np.array(result["unitary"])
        unitary = pairs[:, :, 0] + 1j * pairs[:, :, 1]
        np.testing.assert_allclose(unitary.conj().T @ unitary, np.eye(2), atol=1e-12)
        json.dumps(result, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
