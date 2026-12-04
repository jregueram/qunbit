"""Small, explicit CPU simulations for quantum-finance research.

Every quantum circuit in this module is simulated by NumPy. No function uses a
physical QPU, places an order, or establishes a speedup or investment return.
Statevectors use big-endian qubits: qubit zero is the leftmost bit of a string.
The hard 12-qubit cap keeps an individual statevector small; time still grows
exponentially. Algorithms inspired by published work are independent generic
implementations, not reproductions of private bank or vendor implementations.
"""
from __future__ import annotations

from math import log2

import numpy as np
from scipy.optimize import minimize

MAX_QUBITS = 12
BACKEND = "numpy_cpu_statevector_simulator"
QUANTUM_HARDWARE = False


def _integer(value, name, minimum=1, maximum=None):
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, (int, np.integer)):
        raise ValueError(f"{name} must be an integer")
    value = int(value)
    if value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _qubits(n):
    return _integer(n, "n_qubits", 1, MAX_QUBITS)


def _finite_array(value, ndim, name):
    a = np.asarray(value, dtype=float)
    if a.ndim != ndim or a.size == 0 or not np.isfinite(a).all():
        raise ValueError(f"{name} must be a nonempty finite {ndim}D array")
    return a


def _matrix(value):
    q = _finite_array(value, 2, "Q")
    if q.shape[0] != q.shape[1]:
        raise ValueError("Q must be square")
    _qubits(len(q))
    if np.max(np.abs(q)) > np.finfo(float).max / (4 * len(q) ** 2):
        raise ValueError("Q magnitude would overflow binary energy evaluation")
    # x'Qx depends only on the symmetric part, including for upper-triangular Q.
    return q / 2 + q.T / 2


def basis_bits(n_qubits):
    """All bitstrings, big-endian, in the same order as statevector amplitudes."""
    n = _qubits(n_qubits)
    return ((np.arange(1 << n)[:, None] >> np.arange(n - 1, -1, -1)) & 1).astype(int)


def zero_state(n_qubits):
    state = np.zeros(1 << _qubits(n_qubits), dtype=complex)
    state[0] = 1
    return state


def _state(value):
    state = np.asarray(value, dtype=complex)
    if state.ndim != 1 or len(state) < 2 or len(state) & (len(state) - 1):
        raise ValueError("state must have power-of-two length >= 2")
    n = _qubits(int(log2(len(state))))
    if not np.isfinite(state).all() or not np.isclose(np.vdot(state, state).real, 1, atol=1e-9, rtol=1e-9):
        raise ValueError("state must be finite and normalized")
    return state.copy(), n


def rx(angle):
    c, s = np.cos(angle / 2), np.sin(angle / 2)
    return np.array([[c, -1j * s], [-1j * s, c]], dtype=complex)


def ry(angle):
    c, s = np.cos(angle / 2), np.sin(angle / 2)
    return np.array([[c, -s], [s, c]], dtype=complex)


def rz(angle):
    return np.diag(np.exp(np.array([-0.5j, 0.5j]) * angle))


def _gate(state, gate, qubit, n):
    moved = np.moveaxis(state.reshape((2,) * n), qubit, 0)
    transformed = gate @ moved.reshape(2, -1)
    return np.moveaxis(transformed.reshape(moved.shape), 0, qubit).reshape(-1)


def apply_gate(state, gate, qubit):
    """Apply a validated single-qubit unitary without mutating its input."""
    state, n = _state(state)
    qubit = _integer(qubit, "qubit", 0, n - 1)
    gate = np.asarray(gate, dtype=complex)
    if gate.shape != (2, 2) or not np.isfinite(gate).all() or not np.allclose(gate.conj().T @ gate, np.eye(2), atol=1e-10):
        raise ValueError("gate must be a finite 2x2 unitary")
    return _gate(state, gate, qubit, n)


def _cnot(state, control, target, n):
    indices = np.arange(len(state))
    permutation = indices ^ (((indices >> (n - 1 - control)) & 1) << (n - 1 - target))
    return state[permutation]


def apply_cnot(state, control, target):
    state, n = _state(state)
    control = _integer(control, "control", 0, n - 1)
    target = _integer(target, "target", 0, n - 1)
    if control == target:
        raise ValueError("control and target must differ")
    return _cnot(state, control, target, n)


def qubo_to_ising(Q):
    """Exact identity x'Qx = offset + sum(h_i*z_i) + sum_{i<j}(J_ij*z_i*z_j).

    z_i = 1-2*x_i. J is UPPER triangular, so do not sum it twice.
    Non-symmetric Q is symmetrized without changing any binary energy.
    """
    q = _matrix(Q)
    return {"h": (-q.sum(axis=1) / 2).tolist(),
            "J": np.triu(q / 2, 1).tolist(),
            "offset": float((q.sum() + np.trace(q)) / 4),
            "convention": "z=1-2*x; offset+h@z+sum(i<j,J[i,j]*z[i]*z[j])"}


def ising_energy(z, h, J, offset=0.0):
    z = _finite_array(z, 1, "z")
    h = _finite_array(h, 1, "h")
    j = _finite_array(J, 2, "J")
    if h.shape != z.shape or j.shape != (len(z), len(z)) or not np.all(np.isin(z, [-1, 1])):
        raise ValueError("spins must be +/-1 and dimensions must match")
    if not np.isfinite(offset):
        raise ValueError("offset must be finite")
    return float(offset + h @ z + np.sum(np.triu(j, 1) * np.outer(z, z)))


def qubo_energy(x, Q):
    q = _matrix(Q)
    x = _finite_array(x, 1, "x")
    if x.shape != (len(q),) or not np.all(np.isin(x, [0, 1])):
        raise ValueError("x must contain one binary value per Q row")
    return float(x @ q @ x)


def _ansatz(parameters, n, layers, initial=None):
    state = zero_state(n) if initial is None else initial.copy()
    angles = np.asarray(parameters).reshape(layers, n, 2)
    for layer in angles:
        for qubit in range(n):
            state = _gate(state, ry(layer[qubit, 0]), qubit, n)
            state = _gate(state, rz(layer[qubit, 1]), qubit, n)
        for qubit in range(n - 1):
            state = _cnot(state, qubit, qubit + 1, n)
    return state


def qaoa_distribution(energies, n_qubits, gamma, beta):
    """Unscaled p=1 QAOA probabilities for an explicit diagonal Hamiltonian.

    Uses exactly exp(-i*gamma*C), then exp(-i*beta*X) on every qubit. ``energies``
    are ordered by integer basis index. This low-level function intentionally
    does not apply solve_qubo's energy normalization and can compare identical
    inputs/angles against Qunbit's pure-Python tournament simulator.
    """
    n = _qubits(n_qubits)
    energies = _finite_array(energies, 1, "energies")
    if len(energies) != 1 << n:
        raise ValueError("energies must contain 2**n_qubits values")
    if not np.isfinite([gamma, beta]).all():
        raise ValueError("angles must be finite")
    state = np.exp(-1j * gamma * energies) / np.sqrt(1 << n)
    for qubit in range(n):
        state = _gate(state, rx(2 * beta), qubit, n)
    probabilities = np.abs(state) ** 2
    return probabilities / probabilities.sum()


def solve_qubo(Q, method="qaoa", seed=0, maxiter=80, *, layers=2, shots=1024,
               annealing_steps=None, restarts=4, evolution_time=12.0):
    """Minimize x'Qx using exact search, QAOA/VQE simulation, or CLASSICAL SA.

    QAOA/VQE optimize exact simulator expectations with COBYLA and return the
    best of ``shots`` samples from the final state. They do NOT inspect the
    full support to pick an exact optimum. Classical energy enumeration used
    to simulate a diagonal Hamiltonian does not constitute quantum speedup.
    All methods have a hard 12-variable limit. External constants are excluded.
    Returns only JSON-serializable values; optimizer budget exhaustion is shown.
    """
    q = _matrix(Q)
    n = len(q)
    maxiter = _integer(maxiter, "maxiter", 1, 100000)
    layers = _integer(layers, "layers", 1, 6)
    shots = _integer(shots, "shots", 1, 1000000)
    restarts = _integer(restarts, "restarts", 1, 100)
    if method not in {"exact", "qaoa", "vqe", "annealing", "quantum_annealing"}:
        raise ValueError("unknown QUBO solver")
    rng = np.random.default_rng(seed)
    common = {"method": method, "n_variables": n, "seed": int(seed),
              "energy_convention": "x @ Q @ x; external offset excluded",
              "physical_qpu": False, "profitability_proven": False,
              "quantum_speedup_demonstrated": False, "optimality_proven": False}
    if method == "annealing":
        steps = _integer(annealing_steps if annealing_steps is not None else maxiter * 20,
                         "annealing_steps", 1, 1000000)
        scale = max(float(np.max(np.abs(q))) * n, 1e-12)
        best_x, best_energy = None, float("inf")
        for _ in range(restarts):
            x = rng.integers(0, 2, n)
            current = float(x @ q @ x)
            if current < best_energy:
                best_x, best_energy = x.copy(), current
            for step in range(steps):
                i = int(rng.integers(n))
                direction = 1 - 2 * x[i]
                delta = float(2 * direction * (q[i] @ x) + q[i, i])
                temperature = scale * (1e-4 ** (step / max(1, steps - 1)))
                if delta <= 0 or rng.random() < np.exp(-delta / temperature):
                    x[i] = 1 - x[i]
                    current = float(x @ q @ x)
                    if current < best_energy:
                        best_x, best_energy = x.copy(), current
        return {**common, "backend": "numpy_classical_simulated_annealing",
                "algorithm_class": "classical", "x": best_x.tolist(),
                "bitstring": "".join(map(str, best_x)), "energy": best_energy,
                "expected_energy": None, "evaluations": restarts * (steps + 1),
                "shots": 0, "limitations": ["classical heuristic; no optimality certificate"]}
    bits = basis_bits(n)
    energies = np.einsum("bi,ij,bj->b", bits, q, bits)
    if method == "exact":
        index = int(np.argmin(energies))
        x = bits[index]
        return {**common, "backend": "numpy_classical_enumeration",
                "algorithm_class": "classical", "optimality_proven": True,
                "x": x.tolist(), "bitstring": "".join(map(str, x)),
                "energy": float(energies[index]), "expected_energy": float(energies[index]),
                "evaluations": len(energies), "shots": 0,
                "limitations": ["exhaustive exponential-time classical baseline"]}
    scale = max(float(np.ptp(energies)), 1e-12)
    center = float(energies.min() / 2 + energies.max() / 2)
    normalized = (energies - center) / scale
    if method == "quantum_annealing":
        # H(s) = -(1-s) sum(X_i) + s H_problem. Use symmetric split steps
        # at the midpoint of each interval, starting in the driver's ground state.
        steps = _integer(annealing_steps if annealing_steps is not None else 128,
                         "annealing_steps", 1, 4096)
        duration = float(evolution_time)
        if not np.isfinite(duration) or duration <= 0:
            raise ValueError("evolution_time must be finite and positive")
        dt = duration / steps
        state = np.full(1 << n, 1 / np.sqrt(1 << n), dtype=complex)
        for k in range(steps):
            progress = (k + 0.5) / steps
            phase = np.exp(-0.5j * dt * progress * normalized)
            state *= phase
            rotation = rx(-2 * dt * (1 - progress))
            for qubit in range(n):
                state = _gate(state, rotation, qubit, n)
            state *= phase
        probabilities = np.abs(state) ** 2
        probabilities /= probabilities.sum()
        counts = rng.multinomial(shots, probabilities)
        observed = np.flatnonzero(counts)
        index = observed[np.argmin(energies[observed])]
        return {**common, "backend": "numpy_transverse_field_annealing",
                "algorithm_class": "local_quantum_simulation",
                "x": bits[index].tolist(), "bitstring": "".join(map(str, bits[index])),
                "energy": float(energies[index]), "expected_energy": float(probabilities @ energies),
                "counts": {"".join(map(str, bits[j])): int(counts[j]) for j in observed},
                "shots": shots, "annealing_steps": steps, "evolution_time": duration,
                "energy_scale": scale, "evaluations": steps,
                "limitations": ["Closed-system discretized evolution in dimensionless time on CPU."]}
    if method == "qaoa":
        initial = rng.uniform(-0.5, 0.5, 2 * layers)

        def circuit(parameters):
            state = np.ones(1 << n, dtype=complex) / np.sqrt(1 << n)
            for gamma, beta in np.asarray(parameters).reshape(layers, 2):
                state *= np.exp(-1j * gamma * normalized)
                for qubit in range(n):
                    state = _gate(state, rx(2 * beta), qubit, n)
            return state
    else:
        initial = rng.uniform(-np.pi, np.pi, 2 * n * layers)

        def circuit(parameters):
            return _ansatz(parameters, n, layers)

    if maxiter < len(initial) + 2:
        raise ValueError(f"COBYLA requires maxiter >= {len(initial) + 2} for this ansatz")

    best_parameters = initial.copy()
    best_expectation = float("inf")

    def objective(parameters):
        nonlocal best_parameters, best_expectation
        probabilities = np.abs(circuit(parameters)) ** 2
        expectation = float(probabilities @ normalized)
        if expectation < best_expectation:
            best_expectation, best_parameters = expectation, np.asarray(parameters).copy()
        return expectation

    optimized = minimize(objective, initial, method="COBYLA",
                         options={"maxiter": maxiter, "rhobeg": 0.6, "tol": 1e-6})
    state = circuit(best_parameters)
    probabilities = np.abs(state) ** 2
    probabilities /= probabilities.sum()
    measured = rng.choice(len(state), size=shots, p=probabilities)
    index = int(measured[np.argmin(energies[measured])])
    modal = int(np.argmax(probabilities))
    x = bits[index]
    return {**common, "backend": BACKEND, "algorithm_class": "quantum_circuit_simulation",
            "x": x.tolist(), "bitstring": "".join(map(str, x)),
            "energy": float(energies[index]), "expected_energy": float(probabilities @ energies),
            "selection": "lowest energy among final sampled bitstrings",
            "selected_probability": float(probabilities[index]),
            "most_probable_bitstring": "".join(map(str, bits[modal])),
            "most_probable_energy": float(energies[modal]), "shots": shots,
            "parameters": best_parameters.tolist(), "layers": layers,
            "evaluations": int(optimized.nfev), "optimizer_converged": bool(optimized.success),
            "optimizer_message": str(optimized.message),
            "limitations": ["ideal noiseless classical statevector simulation",
                            "finite-shot final selection; no optimality guarantee",
                            "exact expectations and explicit energies used during simulation",
                            "no physical execution or investment evidence"]}


def _observables(state, n):
    probabilities = np.abs(state) ** 2
    bits = basis_bits(n)
    signs = 1 - 2 * bits
    zs = probabilities @ signs
    xs, ys = [], []
    indices = np.arange(len(state))
    for qubit in range(n):
        flipped = indices ^ (1 << (n - 1 - qubit))
        xs.append(float(np.vdot(state, state[flipped]).real))
        ys.append(float(np.vdot(state, -1j * signs[:, qubit] * state[flipped]).real))
    zz = [float(probabilities @ (signs[:, i] * signs[:, i + 1])) for i in range(n - 1)]
    return np.r_[zs, xs, ys, zz]


def _projection(n_features, n_qubits, seed):
    return np.random.default_rng(seed).normal(size=(n_features, n_qubits)) / np.sqrt(n_features)


def _encoded_state(features, n_qubits, projection):
    angles = 2 * np.arctan(np.asarray(features) @ projection)
    state = zero_state(n_qubits)
    for qubit in range(n_qubits):
        state = _gate(state, ry(angles[qubit]), qubit, n_qubits)
        state = _gate(state, rz(angles[qubit] ** 2 / np.pi), qubit, n_qubits)
    return state


def feature_states(X, *, n_qubits=4, layers=2, seed=0):
    """Data re-uploading and fixed entanglers, not bank-specific intellectual property."""
    X = _finite_array(X, 2, "X")
    n = _qubits(n_qubits)
    layers = _integer(layers, "layers", 1, 6)
    if X.shape[0] * (1 << n) > (1 << 22):
        raise ValueError("feature-state batch exceeds the 64 MiB amplitude budget")
    projection = _projection(X.shape[1], n, seed)
    params = np.random.default_rng(seed + 1).uniform(-np.pi, np.pi, (layers, n, 2))
    states = []
    for row in X:
        state = zero_state(n)
        angles = 2 * np.arctan(row @ projection)
        for layer in params:
            for qubit in range(n):
                state = _gate(state, ry(angles[qubit]), qubit, n)
                state = _gate(state, rz(angles[qubit] ** 2 / np.pi), qubit, n)
            state = _ansatz(layer, n, 1, state)
        states.append(state)
    return np.stack(states)


def projected_quantum_features(X, *, n_qubits=4, layers=2, seed=0):
    """Public generic projected quantum feature map: X,Y,Z and neighbor ZZ.

    Returns 4*n_qubits-1 real features. It does not reproduce HSBC PQFM,
    FirstQFM, proprietary data encodings, training, or bank performance.
    """
    states = feature_states(X, n_qubits=n_qubits, layers=layers, seed=seed)
    return np.stack([_observables(state, n_qubits) for state in states])


def quantum_kernel(X, Y=None, *, n_qubits=4, layers=2, seed=0, kind="fidelity", gamma=1.0):
    """Fidelity kernel |<phi(x)|phi(y)>|^2, or RBF on projected observables."""
    x = _finite_array(X, 2, "X")
    y = x if Y is None else _finite_array(Y, 2, "Y")
    if x.shape[1] != y.shape[1] or x.shape[0] * y.shape[0] > 4_000_000:
        raise ValueError("feature dimensions mismatch or kernel matrix exceeds limit")
    if kind == "fidelity":
        sx = feature_states(x, n_qubits=n_qubits, layers=layers, seed=seed)
        sy = sx if Y is None else feature_states(y, n_qubits=n_qubits, layers=layers, seed=seed)
        return np.clip(np.abs(sx.conj() @ sy.T) ** 2, 0, 1)
    if kind == "projected":
        if not np.isfinite(gamma) or gamma <= 0:
            raise ValueError("gamma must be positive")
        px = projected_quantum_features(x, n_qubits=n_qubits, layers=layers, seed=seed)
        py = px if Y is None else projected_quantum_features(y, n_qubits=n_qubits, layers=layers, seed=seed)
        distance = np.maximum(0, (px * px).sum(1)[:, None] + (py * py).sum(1)[None, :] - 2 * px @ py.T)
        return np.exp(-gamma * distance)
    raise ValueError("kind must be fidelity or projected")


def hyperbolic_embedding(X, *, curvature=1.0):
    """Origin exponential map into the open Poincare ball; entirely classical."""
    x = _finite_array(X, 2, "X")
    if not np.isfinite(curvature) or curvature <= 0:
        raise ValueError("curvature must be positive")
    # Normalize direction before squaring to remain finite for large inputs.
    maximum = np.max(np.abs(x), axis=1, keepdims=True)
    direction = np.divide(x, maximum, out=np.zeros_like(x), where=maximum > 0)
    direction_norm = np.linalg.norm(direction, axis=1, keepdims=True)
    unit = np.divide(direction, direction_norm, out=np.zeros_like(x), where=direction_norm > 0)
    with np.errstate(over="ignore"):
        radial = np.tanh(np.sqrt(curvature) * maximum * direction_norm)
    radial = np.minimum(radial, 1 - 1e-12) / np.sqrt(curvature)
    return unit * radial


class QuantumReservoir:
    """Generic coherent recurrent reservoir simulated on a CPU.

    A fixed seeded circuit evolves a persistent pure state after each input
    rotation. This is a unitary memory model, not the density-matrix input-reset
    protocol or FirstQFM's undisclosed trained financial pipeline. A classical
    ridge readout can be fitted to already-aligned, matured targets.
    """
    def __init__(self, n_qubits=4, layers=2, seed=0):
        self.n_qubits = _qubits(n_qubits)
        self.layers = _integer(layers, "layers", 1, 6)
        self.seed = int(seed)
        self.parameters = np.random.default_rng(seed).uniform(-np.pi, np.pi, (layers, n_qubits, 2))
        self.projection = None
        self.readout = None
        self.reset()

    def reset(self):
        self.state = zero_state(self.n_qubits)
        return self

    def step(self, features):
        x = _finite_array(features, 1, "features")
        if self.projection is None:
            self.projection = _projection(len(x), self.n_qubits, self.seed + 11)
        if self.projection.shape[0] != len(x):
            raise ValueError("reservoir input dimension changed")
        for qubit, angle in enumerate(2 * np.arctan(x @ self.projection)):
            self.state = _gate(self.state, ry(angle), qubit, self.n_qubits)
        self.state = _ansatz(self.parameters, self.n_qubits, self.layers, self.state)
        return _observables(self.state, self.n_qubits)

    def transform(self, X, *, reset=True):
        x = _finite_array(X, 2, "X")
        if reset:
            self.reset()
        return np.stack([self.step(row) for row in x])

    def fit_readout(self, X, y, *, alpha=1e-3):
        y = _finite_array(y, 1, "y")
        if not np.isfinite(alpha) or alpha <= 0:
            raise ValueError("alpha must be positive")
        features = self.transform(X, reset=True)
        if len(y) != len(features):
            raise ValueError("y must align with X; construct causal targets before calling")
        design = np.c_[np.ones(len(features)), features]
        penalty = np.eye(design.shape[1]) * alpha
        penalty[0, 0] = 0
        self.readout = np.linalg.solve(design.T @ design + penalty, design.T @ y)
        return self

    def predict(self, X, *, reset=True):
        if self.readout is None:
            raise RuntimeError("fit_readout must be called first")
        features = self.transform(X, reset=reset)
        return np.c_[np.ones(len(features)), features] @ self.readout


def feature_transform(X, method="pqfm", seed=0, n_qubits=4, *, layers=2, curvature=1.0):
    """Array-in/array-out entry point; no implicit training or data standardization."""
    if method in {"pqfm", "projected", "quantum_features"}:
        return projected_quantum_features(X, n_qubits=n_qubits, layers=layers, seed=seed)
    if method == "qrc":
        return QuantumReservoir(n_qubits, layers, seed).transform(X)
    if method == "hyperbolic":
        return hyperbolic_embedding(X, curvature=curvature)
    if method == "qlstm":
        return QuantumLSTMFeatures(n_qubits=n_qubits, layers=layers, seed=seed).transform(X)
    raise ValueError("method must be pqfm, qrc, hyperbolic, or qlstm")


class VariationalQuantumClassifier:
    """Train a binary variational classifier by actual simulator evaluations.

    Standardization is fitted on training X only. COBYLA minimizes binary cross
    entropy of the first qubit's measurement; the circuit parameters change.
    A caller must supply chronological splits and matured labels. This class
    does not perform an investment backtest or claim out-of-sample success.
    """
    def __init__(self, n_qubits=3, layers=1, *, seed=0, maxiter=100):
        self.n_qubits = _qubits(n_qubits)
        self.layers = _integer(layers, "layers", 1, 6)
        self.maxiter = _integer(maxiter, "maxiter", 1, 100000)
        self.seed = int(seed)
        self.parameters = None
        self.training_report = None

    def _probabilities(self, standardized, parameters):
        result = []
        midpoint = 1 << (self.n_qubits - 1)
        for row in standardized:
            state = _ansatz(parameters, self.n_qubits, self.layers,
                            _encoded_state(row, self.n_qubits, self.projection))
            result.append(float(np.sum(np.abs(state[midpoint:]) ** 2)))
        return np.clip(result, 1e-10, 1 - 1e-10)

    def fit(self, X, y):
        x = _finite_array(X, 2, "X")
        y = _finite_array(y, 1, "y")
        if len(y) != len(x) or set(np.unique(y)) != {0, 1}:
            raise ValueError("binary y must align with X and contain both classes")
        if len(x) > 2048:
            raise ValueError("local VQC training is limited to 2048 observations")
        self.mean_ = x.mean(axis=0)
        self.scale_ = np.maximum(x.std(axis=0), 1e-12)
        self.projection = _projection(x.shape[1], self.n_qubits, self.seed + 21)
        standardized = (x - self.mean_) / self.scale_
        initial = np.random.default_rng(self.seed).normal(0, 0.3, 2 * self.n_qubits * self.layers)
        if self.maxiter < len(initial) + 2:
            raise ValueError(f"COBYLA requires maxiter >= {len(initial) + 2} for this classifier")
        best, best_loss = initial.copy(), float("inf")

        def loss(parameters):
            nonlocal best, best_loss
            p = self._probabilities(standardized, parameters)
            value = float(-np.mean(y * np.log(p) + (1 - y) * np.log1p(-p)))
            if value < best_loss:
                best, best_loss = np.asarray(parameters).copy(), value
            return value

        initial_loss = loss(initial)
        result = minimize(loss, initial, method="COBYLA",
                          options={"maxiter": self.maxiter, "rhobeg": 0.5, "tol": 1e-6})
        self.parameters = best
        self.training_report = {"initial_loss": initial_loss, "final_loss": best_loss,
                                "evaluations": int(result.nfev), "converged": bool(result.success),
                                "optimizer_message": str(result.message), "backend": BACKEND,
                                "training_only": True, "physical_qpu": False}
        return self

    def predict_proba(self, X):
        if self.parameters is None:
            raise RuntimeError("fit must be called first")
        x = _finite_array(X, 2, "X")
        if x.shape[1] != len(self.mean_):
            raise ValueError("feature dimension changed")
        p = self._probabilities((x - self.mean_) / self.scale_, self.parameters)
        return np.column_stack((1 - p, p))

    def predict(self, X):
        return (self.predict_proba(X)[:, 1] >= 0.5).astype(int)


class QuantumLSTMFeatures:
    """Small quantum-gated recurrent feature model, not a paper reproduction.

    Four fixed random variational circuits generate input, forget, output and
    candidate gates. Classical cell-state updates follow LSTM equations. Only
    the optional ridge readout is trained; the quantum gate parameters are NOT
    trained. Use VariationalQuantumClassifier for a trainable quantum circuit.
    """
    def __init__(self, n_qubits=2, layers=1, *, hidden_size=None, seed=0):
        self.n_qubits = _qubits(n_qubits)
        self.layers = _integer(layers, "layers", 1, 6)
        self.hidden_size = _integer(hidden_size if hidden_size is not None else n_qubits,
                                    "hidden_size", 1, n_qubits)
        self.seed = int(seed)
        self.parameters = np.random.default_rng(seed).uniform(-np.pi, np.pi, (4, layers, n_qubits, 2))
        self.projection = None
        self.readout = None
        self.reset()

    def reset(self):
        self.hidden = np.zeros(self.hidden_size)
        self.cell = np.zeros(self.hidden_size)
        return self

    def step(self, features):
        x = _finite_array(features, 1, "features")
        joined = np.r_[x, self.hidden]
        if self.projection is None:
            self.projection = _projection(len(joined), self.n_qubits, self.seed + 31)
        if self.projection.shape[0] != len(joined):
            raise ValueError("recurrent input dimension changed")
        encoded = _encoded_state(joined, self.n_qubits, self.projection)
        z_signs = 1 - 2 * basis_bits(self.n_qubits)
        gates = []
        for parameters in self.parameters:
            state = _ansatz(parameters, self.n_qubits, self.layers, encoded)
            gates.append((np.abs(state) ** 2 @ z_signs)[:self.hidden_size])
        input_gate, forget_gate, output_gate = [1 / (1 + np.exp(-2 * gate)) for gate in gates[:3]]
        candidate = np.tanh(gates[3])
        self.cell = forget_gate * self.cell + input_gate * candidate
        self.hidden = output_gate * np.tanh(self.cell)
        return self.hidden.copy()

    def transform(self, X, *, reset=True):
        x = _finite_array(X, 2, "X")
        if reset:
            self.reset()
        return np.stack([self.step(row) for row in x])

    def fit_readout(self, X, y, *, alpha=1e-3):
        y = _finite_array(y, 1, "y")
        if not np.isfinite(alpha) or alpha <= 0:
            raise ValueError("alpha must be positive")
        features = self.transform(X)
        if len(features) != len(y):
            raise ValueError("y must align with X")
        design = np.c_[np.ones(len(features)), features]
        penalty = np.eye(design.shape[1]) * alpha
        penalty[0, 0] = 0
        self.readout = np.linalg.solve(design.T @ design + penalty, design.T @ y)
        return self

    def predict(self, X, *, reset=True):
        if self.readout is None:
            raise RuntimeError("fit_readout must be called first")
        features = self.transform(X, reset=reset)
        return np.c_[np.ones(len(features)), features] @ self.readout


def quantum_amplitude_estimation(amplitude, *, estimation_qubits=5, shots=2048, seed=0):
    """Canonical Bernoulli QAE via the exact QPE measurement distribution.

    ``amplitude`` is the GOOD-STATE PROBABILITY a, not sqrt(a). With theta =
    asin(sqrt(a)), QPE sees phases +/-theta/pi with equal mass. This routine
    evaluates their Dirichlet kernels on a classical CPU, samples outcomes,
    and maps y to sin(pi*y/2**m)**2. It models the canonical algorithm's finite
    resolution without constructing a large controlled-unitary circuit.
    Input amplitude is already known; this is not a speedup demonstration.
    """
    if not np.isscalar(amplitude) or not np.isfinite(amplitude) or not 0 <= amplitude <= 1:
        raise ValueError("amplitude must be a good-state probability in [0,1]")
    m = _integer(estimation_qubits, "estimation_qubits", 1, 12)
    shots = _integer(shots, "shots", 1, 1000000)
    size = 1 << m
    phase = float(np.arcsin(np.sqrt(amplitude)) / np.pi)
    outcomes = np.arange(size)

    def qpe_distribution(phi):
        delta = (phi % 1) - outcomes / size
        weights = (np.sinc(size * delta) / np.sinc(delta)) ** 2
        weights = np.maximum(weights, 0)
        return weights / weights.sum()

    probabilities = (qpe_distribution(phase) + qpe_distribution(-phase)) / 2
    probabilities /= probabilities.sum()
    counts = np.random.default_rng(seed).multinomial(shots, probabilities)
    selected = int(np.argmax(counts))
    estimate = float(np.sin(np.pi * selected / size) ** 2)
    return {"algorithm": "canonical_QAE_QPE_distribution_simulation",
            "backend": "numpy_classical_analytic_QPE_distribution", "physical_qpu": False,
            "estimate": estimate, "input_probability": float(amplitude),
            "absolute_error": abs(estimate - float(amplitude)),
            "estimation_qubits": m, "shots": shots, "outcome": selected,
            "probabilities": probabilities.tolist(), "counts": counts.tolist(),
            "grover_iterations_per_ideal_QPE_trial": size - 1,
            "state_preparation_cost_included": False, "quantum_speedup_demonstrated": False,
            "limitations": ["classical simulation with known input probability",
                            "finite-resolution point estimate; not a confidence guarantee",
                            "no physical oracles, noisy device, or fault-tolerant execution"]}


def quantum_expectation(values, probabilities=None, *, estimation_qubits=5, shots=2048, seed=0):
    """Map a finite weighted expectation to Bernoulli QAE; loading is CLASSICAL."""
    values = _finite_array(values, 1, "values")
    p = np.ones(len(values)) / len(values) if probabilities is None else _finite_array(probabilities, 1, "probabilities")
    if len(p) != len(values) or np.any(p < 0) or not np.isclose(p.sum(), 1, atol=1e-10, rtol=0):
        raise ValueError("probabilities must align, be nonnegative and sum to one")
    lo, hi = float(values.min()), float(values.max())
    exact = float(p @ values)
    amplitude = 0.0 if hi == lo else float(np.clip((exact - lo) / (hi - lo), 0, 1))
    result = quantum_amplitude_estimation(amplitude, estimation_qubits=estimation_qubits, shots=shots, seed=seed)
    result.update({"expectation_estimate": lo + (hi - lo) * result["estimate"],
                   "exact_classical_expectation": exact, "value_bounds": [lo, hi],
                   "loading": "exact classical weighted sum supplied as QAE probability"})
    return result


def quantum_signal_processing(x, phases):
    """Evaluate U=e^(i*phi0*Z) prod_j[W(x)e^(i*phij*Z)] for |x|<=1.

    W(x)=[[x,i*sqrt(1-x*x)],[i*sqrt(1-x*x),x]]. The caller supplies phases;
    polynomial phase synthesis and a financial payoff encoding are not implied.
    Complex entries are returned as [real, imaginary] pairs for valid JSON.
    """
    if not np.isscalar(x) or not np.isfinite(x) or not -1 <= x <= 1:
        raise ValueError("signal x must lie in [-1,1]")
    phases = _finite_array(phases, 1, "phases")
    if len(phases) > 1025:
        raise ValueError("at most 1025 phases are supported")
    signal = np.array([[x, 1j * np.sqrt(max(0, 1 - x*x))],
                       [1j * np.sqrt(max(0, 1 - x*x)), x]], dtype=complex)
    z_phase = lambda phi: np.diag([np.exp(1j * phi), np.exp(-1j * phi)])
    unitary = z_phase(phases[0])
    for phi in phases[1:]:
        unitary = unitary @ signal @ z_phase(phi)
    return {"algorithm": "single_qubit_QSP_phase_sequence", "backend": BACKEND,
            "physical_qpu": False, "signal": float(x), "degree": len(phases) - 1,
            "amplitude_zero": [float(unitary[0, 0].real), float(unitary[0, 0].imag)],
            "probability_zero": float(abs(unitary[0, 0]) ** 2),
            "unitary": np.stack((unitary.real, unitary.imag), axis=-1).tolist(),
            "limitations": ["user-supplied phases; no automatic polynomial synthesis",
                            "no derivative-pricing circuit or quantum speedup claim"]}


def _graph(adjacency):
    a = _finite_array(adjacency, 2, "adjacency")
    if a.shape[0] != a.shape[1] or len(a) > 512 or not np.array_equal(a, a.T):
        raise ValueError("adjacency must be symmetric, square and at most 512 nodes")
    if not np.all(np.isin(a, [0, 1])) or np.any(np.diag(a)):
        raise ValueError("simple undirected unweighted graph requires 0/1 entries and no self loops")
    return a.astype(bool)


def reduce_mis(adjacency):
    """Safe isolated-node, leaf and closed-neighborhood domination reductions.

    These rules preserve an UNWEIGHTED maximum independent set. This generic
    implementation is not qReduMIS, KaMIS, or a reproduced published result.
    """
    a = _graph(adjacency)
    remaining = set(range(len(a)))
    selected = []
    reductions = []
    while remaining:
        neighbors = {v: {u for u in remaining if a[v, u]} for v in remaining}
        easy = next((v for v in sorted(remaining) if len(neighbors[v]) <= 1), None)
        if easy is not None:
            removed = {easy} | neighbors[easy]
            selected.append(easy)
            reductions.append({"rule": "isolated" if not neighbors[easy] else "leaf",
                               "selected": easy, "removed": sorted(removed)})
            remaining -= removed
            continue
        dominated = None
        for u in sorted(remaining):
            closed_u = neighbors[u] | {u}
            for v in sorted(neighbors[u]):
                closed_v = neighbors[v] | {v}
                if closed_u <= closed_v:
                    dominated = (u, v)
                    break
            if dominated is not None:
                break
        if dominated is None:
            break
        u, v = dominated
        remaining.remove(v)
        reductions.append({"rule": "closed_neighborhood_domination", "dominator": u, "removed": [v]})
    order = sorted(remaining)
    return {"selected": sorted(selected), "remaining": order,
            "reduced_adjacency": a[np.ix_(order, order)].astype(int).tolist(),
            "reductions": reductions, "unweighted_only": True,
            "implementation": "independent safe graph reductions, not qReduMIS reproduction"}


def solve_mis(adjacency, method="qaoa", *, penalty=2.0, seed=0, maxiter=80, **solver_kwargs):
    """Safe reductions + local QUBO solver + explicit independence repair."""
    a = _graph(adjacency)
    if not np.isfinite(penalty) or penalty <= 1:
        raise ValueError("penalty must exceed 1 to make a global optimum independent")
    if method not in {"exact", "qaoa", "vqe", "annealing", "quantum_annealing"}:
        raise ValueError("unsupported MIS solver")
    reduced = reduce_mis(a)
    order = reduced["remaining"]
    if len(order) > MAX_QUBITS:
        raise ValueError(f"safe reductions leave {len(order)} nodes; local solver limit is {MAX_QUBITS}")
    selected = set(reduced["selected"])
    solver, repaired = None, False
    if order:
        sub = a[np.ix_(order, order)].astype(float)
        q = penalty * sub / 2 - np.eye(len(order))
        solver = solve_qubo(q, method=method, seed=seed, maxiter=maxiter, **solver_kwargs)
        local = {i for i, bit in enumerate(solver["x"]) if bit}
        while any(sub[i, j] for i in local for j in local):
            remove = max(local, key=lambda i: (sum(sub[i, j] for j in local), i))
            local.remove(remove)
            repaired = True
        for i in sorted(set(range(len(order))) - local, key=lambda i: (sub[i].sum(), i)):
            if not any(sub[i, j] for j in local):
                local.add(i)
        selected.update(order[i] for i in local)
    independent = not any(a[i, j] for i in selected for j in selected)
    if not independent:
        raise RuntimeError("internal MIS reconstruction failed")
    return {"selected": sorted(selected), "size": len(selected), "independent": independent,
            "optimality_proven": not order or method == "exact", "repaired": repaired,
            "reductions": reduced["reductions"], "remaining_nodes": len(order), "solver": solver,
            "physical_qpu": False, "algorithm": "safe_graph_reductions_plus_" + method,
            "reference_relationship": "generic research direction; not a qReduMIS reproduction"}


class QuantumPolicy:
    """Small simulated variational policy with a real REINFORCE update.

    Actions partition computational-basis outcomes by index modulo n_actions.
    ``update`` consumes already collected states/actions/advantages and applies
    a parameter-shift gradient to their log probabilities. It is not a complete
    trading environment, PPO/A3C implementation, or an audited trading agent.
    """
    def __init__(self, n_features, n_actions=3, *, n_qubits=3, layers=1, seed=0):
        self.n_qubits = _qubits(n_qubits)
        self.n_features = _integer(n_features, "n_features", 1, 10000)
        self.n_actions = _integer(n_actions, "n_actions", 2, 1 << self.n_qubits)
        self.layers = _integer(layers, "layers", 1, 6)
        self.rng = np.random.default_rng(seed)
        self.projection = _projection(n_features, n_qubits, seed + 41)
        self.parameters = self.rng.normal(0, 0.3, 2 * n_qubits * layers)

    def _probability(self, features, parameters):
        state = _ansatz(parameters, self.n_qubits, self.layers,
                        _encoded_state(features, self.n_qubits, self.projection))
        probabilities = np.bincount(np.arange(len(state)) % self.n_actions,
                                    weights=np.abs(state) ** 2, minlength=self.n_actions)
        return probabilities / probabilities.sum()

    def probabilities(self, features):
        x = _finite_array(features, 1, "features")
        if len(x) != self.n_features:
            raise ValueError("feature dimension mismatch")
        return self._probability(x, self.parameters)

    def act(self, features, *, deterministic=False):
        p = self.probabilities(features)
        return int(np.argmax(p) if deterministic else self.rng.choice(self.n_actions, p=p))

    def update(self, states, actions, advantages, *, learning_rate=0.01):
        x = _finite_array(states, 2, "states")
        actions = _finite_array(actions, 1, "actions")
        advantages = _finite_array(advantages, 1, "advantages")
        if x.shape[1] != self.n_features or len(x) != len(actions) or len(x) != len(advantages):
            raise ValueError("trajectory dimensions mismatch")
        if not np.all(actions == actions.astype(int)) or np.any(actions < 0) or np.any(actions >= self.n_actions):
            raise ValueError("actions must be valid integer action indices")
        if not np.isfinite(learning_rate) or not 0 < learning_rate <= 1:
            raise ValueError("learning_rate must be in (0,1]")
        if len(x) > 1024:
            raise ValueError("local policy update is limited to 1024 transitions")
        actions = actions.astype(int)
        chosen = np.array([self._probability(row, self.parameters)[action] for row, action in zip(x, actions)])
        chosen = np.maximum(chosen, 1e-12)
        gradient = np.zeros_like(self.parameters)
        for parameter in range(len(self.parameters)):
            plus, minus = self.parameters.copy(), self.parameters.copy()
            plus[parameter] += np.pi / 2
            minus[parameter] -= np.pi / 2
            derivative = np.array([(self._probability(row, plus)[action] - self._probability(row, minus)[action]) / 2
                                   for row, action in zip(x, actions)])
            gradient[parameter] = np.mean(advantages * derivative / chosen)
        norm = float(np.linalg.norm(gradient))
        # Bounded update protects a small prototype from near-zero action probabilities.
        applied = gradient / max(1.0, norm)
        self.parameters += learning_rate * applied
        return {"gradient_norm": norm, "parameter_change_norm": float(learning_rate * np.linalg.norm(applied)),
                "transitions": len(x), "backend": BACKEND, "physical_qpu": False,
                "algorithm": "REINFORCE_with_parameter_shift", "profitability_proven": False}


def sample_counts(state, *, shots=1024, readout_error=0.0, depolarizing=0.0, seed=0):
    """Sample an ideal state with global depolarization and independent readout flips.

    These are declared toy noise models, not hardware-calibrated simulation.
    Global depolarization mixes the density matrix with I/d immediately before
    measurement. It does not model gate-level, coherent or correlated errors.
    """
    state, n = _state(state)
    shots = _integer(shots, "shots", 1, 1000000)
    error = np.asarray(readout_error, dtype=float)
    if error.ndim == 0:
        error = np.full(n, float(error))
    if error.shape != (n,) or not np.isfinite(error).all() or np.any((error < 0) | (error > 1)):
        raise ValueError("readout_error must be a probability or one probability per qubit")
    if not np.isfinite(depolarizing) or not 0 <= depolarizing <= 1:
        raise ValueError("depolarizing must lie in [0,1]")
    p = (1 - depolarizing) * np.abs(state) ** 2 + depolarizing / len(state)
    p /= p.sum()
    rng = np.random.default_rng(seed)
    outcomes = rng.choice(len(state), size=shots, p=p)
    for qubit in range(n):
        outcomes ^= (rng.random(shots) < error[qubit]).astype(int) << (n - 1 - qubit)
    values, counts = np.unique(outcomes, return_counts=True)
    return {format(int(value), f"0{n}b"): int(count) for value, count in zip(values, counts)}


def mitigate_readout(counts, error_rate):
    """Invert a KNOWN independent symmetric bit-flip calibration matrix.

    Inversion may produce negative quasiprobabilities at finite shots. They
    are explicitly reported, then clipped/renormalized for a usable estimate.
    This positivity projection introduces bias and is not error correction.
    """
    if not isinstance(counts, dict) or not counts:
        raise ValueError("counts must be a nonempty bitstring-count dictionary")
    first = next(iter(counts))
    if not isinstance(first, str):
        raise ValueError("count keys must be bitstrings")
    n = _qubits(len(first))
    observed = np.zeros(1 << n)
    for bits, count in counts.items():
        if not isinstance(bits, str) or len(bits) != n or set(bits) - {"0", "1"}:
            raise ValueError("count keys must be equal-length binary strings")
        count = _integer(count, "count", 0, 1000000000)
        observed[int(bits, 2)] += count
    if observed.sum() == 0:
        raise ValueError("counts must have positive total")
    observed /= observed.sum()
    error = np.asarray(error_rate, dtype=float)
    if error.ndim == 0:
        error = np.full(n, float(error))
    if error.shape != (n,) or not np.isfinite(error).all() or np.any((error < 0) | (error >= 0.5)):
        raise ValueError("calibrated error rates must lie in [0,0.5)")
    corrected = observed.copy()
    for qubit, rate in enumerate(error):
        inverse = np.array([[1 - rate, -rate], [-rate, 1 - rate]]) / (1 - 2 * rate)
        corrected = _gate(corrected, inverse, qubit, n).real
    negative_mass = float(-np.minimum(corrected, 0).sum())
    positive = np.maximum(corrected, 0)
    positive /= positive.sum()
    return {"probabilities": positive.tolist(), "quasiprobabilities": corrected.tolist(),
            "negative_mass_before_projection": negative_mass,
            "model": "known_independent_symmetric_readout_bit_flips",
            "physical_calibration_performed": False, "error_correction": False}


def state_diagnostics(state):
    """Normalization, local observables and half-register entanglement entropy."""
    state, n = _state(state)
    probabilities = np.abs(state) ** 2
    cut = n // 2
    singular = np.linalg.svd(state.reshape(1 << cut, -1), compute_uv=False)
    eigenvalues = singular ** 2
    positive = eigenvalues[eigenvalues > 1e-15]
    entropy = float(-np.sum(positive * np.log2(positive)))
    return {"n_qubits": n, "statevector_bytes": int(state.nbytes),
            "normalization": float(probabilities.sum()),
            "half_register_entropy_bits": entropy, "cut_after_qubits": cut,
            "observables_z_x_y_zz": _observables(state, n).tolist(),
            "backend": BACKEND, "physical_qpu": False}


def statevector_to_mps(state, *, max_bond=None):
    """Classical sequential SVD to a matrix-product state; no optimizer implied.

    Returns tensors with axes (left bond, physical bit, right bond). With no
    bond truncation reconstruction is exact up to floating error. Starting
    from a full statevector retains its exponential memory cost.
    """
    state, n = _state(state)
    if max_bond is not None:
        max_bond = _integer(max_bond, "max_bond", 1, 1 << (n // 2))
    tensors = []
    residual = state.reshape(1, -1)
    left = 1
    discarded = 0.0
    for _ in range(n - 1):
        matrix = residual.reshape(left * 2, -1)
        u, s, vh = np.linalg.svd(matrix, full_matrices=False)
        keep = len(s) if max_bond is None else min(max_bond, len(s))
        discarded += float(np.sum(s[keep:] ** 2))
        tensors.append(u[:, :keep].reshape(left, 2, keep))
        residual = s[:keep, None] * vh[:keep]
        left = keep
    tensors.append(residual.reshape(left, 2, 1))
    return {"tensors": tensors, "discarded_squared_weight": discarded,
            "classical": True, "full_statevector_required": True,
            "max_bond_used": max(t.shape[2] for t in tensors)}


def mps_to_statevector(tensors):
    """Reconstruct possibly truncated MPS; output is not silently normalized."""
    if not isinstance(tensors, (list, tuple)) or not tensors:
        raise ValueError("tensors must be a nonempty sequence")
    _qubits(len(tensors))
    arrays = [np.asarray(t, dtype=complex) for t in tensors]
    if any(t.ndim != 3 or t.shape[1] != 2 or not np.isfinite(t).all() for t in arrays):
        raise ValueError("every tensor must be finite with shape (left,2,right)")
    if arrays[0].shape[0] != 1 or arrays[-1].shape[-1] != 1:
        raise ValueError("MPS boundary bonds must be one")
    contracted = arrays[0]
    for tensor in arrays[1:]:
        if contracted.shape[-1] != tensor.shape[0]:
            raise ValueError("MPS neighboring bond dimensions mismatch")
        contracted = np.tensordot(contracted, tensor, axes=(-1, 0))
    return contracted.reshape(-1)
