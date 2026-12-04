import unittest
import numpy as np
from scipy.integrate import solve_ivp
from qunbit_extension.quantum import solve_qubo

class AnnealingTests(unittest.TestCase):
    def test_midpoint_evolution_matches_independent_schrodinger_solution(self):
        x = np.array([[0,1],[1,0]])
        z = np.diag([.5,-.5])
        duration = 7
        def rhs(t, psi):
            s = t / duration
            return -1j * (-(1-s)*x + s*z) @ psi
        state = solve_ivp(rhs, (0,duration), np.ones(2,dtype=complex)/np.sqrt(2),
                          rtol=1e-10, atol=1e-12).y[:,-1]
        r = solve_qubo([[-2]], method="quantum_annealing", annealing_steps=180,
                       evolution_time=duration, shots=512, seed=2)
        self.assertAlmostEqual(r["expected_energy"], -2*abs(state[1])**2, places=4)
        self.assertEqual(sum(r["counts"].values()), 512)
        self.assertFalse(r["physical_qpu"])

    def test_flat_problem_has_both_outcomes_and_invalid_time_rejected(self):
        r = solve_qubo([[0]], method="quantum_annealing", shots=256)
        self.assertEqual(set(r["counts"]), {"0", "1"})
        with self.assertRaises(ValueError):
            solve_qubo([[1]], method="quantum_annealing", evolution_time=float("nan"))
