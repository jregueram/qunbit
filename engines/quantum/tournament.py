"""Local p=1 QAOA statevector and exact enumeration on one shared toy QUBO."""

import cmath
import math
import time


def objective(mask):
    # Four illustrative assets. The squared cardinality penalty is quadratic in the bits.
    selected = [i for i in range(4) if mask & (1 << i)]
    reward = (0.50, 0.65, 0.45, 0.52)
    diagonal_risk = (0.20, 0.25, 0.10, 0.12)
    pair_risk = {
        (0, 1): 0.35,
        (0, 2): 0.12,
        (0, 3): 0.10,
        (1, 2): 0.07,
        (1, 3): 0.30,
        (2, 3): 0.20,
    }
    return (
        3.0 * (len(selected) - 2) ** 2
        + sum(diagonal_risk[i] - reward[i] for i in selected)
        + sum(
            cost
            for (i, j), cost in pair_risk.items()
            if i in selected and j in selected
        )
    )


def probabilities(energies, n, gamma, beta):
    """Apply exp(-i gamma C), then commuting exp(-i beta X) on each wire."""
    dim = 1 << n
    if len(energies) != dim:
        raise ValueError("Número de energías incompatible con qubits")
    state = [cmath.exp(-1j * gamma * energy) / math.sqrt(dim) for energy in energies]
    c, s = math.cos(beta), -1j * math.sin(beta)
    for bit in range(n):
        stride = 1 << bit
        for i in range(dim):
            if not (i & stride):
                j = i | stride
                a, b = state[i], state[j]
                state[i], state[j] = c * a + s * b, s * a + c * b
    return [abs(amplitude) ** 2 for amplitude in state]


def qaoa(energies):
    best = None
    for gi in range(16):
        for bi in range(16):
            gamma = gi * math.pi / 8
            beta = bi * math.pi / 16
            probs = probabilities(energies, 4, gamma, beta)
            mean_energy = sum(p * e for p, e in zip(probs, energies))
            if best is None or mean_energy < best[0]:
                best = (mean_energy, probs, gamma, beta)
    return best


def tournament(solver=qaoa):
    start = time.perf_counter()
    energies = [objective(mask) for mask in range(16)]
    allowed = [mask for mask in range(16) if mask.bit_count() == 2]
    optimal = min(allowed, key=energies.__getitem__)
    classic_ms = (time.perf_counter() - start) * 1000
    result = {
        "source": "QUBO ilustrativo, cuatro activos, elegir dos",
        "cost_chf": 0.0,
        "classic": {"mask": optimal, "objective": energies[optimal], "ms": classic_ms},
        "selection": "clásico exacto",
        "execution_authority": False,
    }
    start = time.perf_counter()
    try:
        energy, probs, gamma, beta = solver(energies)
        if (
            len(probs) != 16
            or not all(math.isfinite(p) and p >= 0 for p in probs)
            or not math.isclose(sum(probs), 1.0, abs_tol=1e-10)
        ):
            raise ValueError("Distribución inválida")
        selected = max(allowed, key=probs.__getitem__)
        result["qaoa"] = {
            "status": "simulador local",
            "depth": 1,
            "qubits": 4,
            "mask": selected,
            "objective": energies[selected],
            "gap": energies[selected] - energies[optimal],
            "gamma": gamma,
            "beta": beta,
            "expected_energy": energy,
            "p_optimal": sum(
                probs[i]
                for i in allowed
                if math.isclose(energies[i], energies[optimal])
            ),
            "p_feasible": sum(probs[i] for i in allowed),
            "ms": (time.perf_counter() - start) * 1000,
        }
    except (ArithmeticError, ValueError, RuntimeError) as exc:
        result["qaoa"] = {"status": "indisponible", "error": type(exc).__name__}
    return result
