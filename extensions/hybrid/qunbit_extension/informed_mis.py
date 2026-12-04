"""Independent, bounded CPU implementation of quantum-informed unweighted MIS reduction."""
import numpy as np

from .quantum import _graph, qaoa_distribution, reduce_mis


def _informer(graph, shots, rng):
    n = len(graph)
    numbers = np.arange(1 << n)
    bits = (numbers[:, None] >> np.arange(n)) & 1
    conflicts = np.einsum("bi,ij,bj->b", bits, graph.astype(int), bits) // 2
    sizes = bits.sum(axis=1)
    energy = 2 * conflicts - sizes
    angles = [(g, b) for g in (0.25, 0.6, 1.0) for b in (-0.45, -0.2, 0.2)]
    distributions = (qaoa_distribution(energy, n, g, b) for g, b in angles)
    probs = min(distributions, key=lambda p: float(p @ energy))
    sampled = rng.choice(numbers, size=shots, p=probs)
    feasible = sampled[conflicts[sampled] == 0]
    if not len(feasible):
        return None
    largest = sizes[feasible].max()
    elite = feasible[sizes[feasible] >= max(1, largest - 1)]
    if not len(elite):
        return None
    return bits[elite].mean(axis=0), np.flatnonzero(bits[feasible[np.argmax(sizes[feasible])]])


def quantum_informed_mis(adjacency, shots=512, seed=0, strategy="inset"):
    """Alternate certified reductions and sampled freeze steps; verify against exhaustive MIS."""
    graph = _graph(adjacency)
    n = len(graph)
    if not 1 <= n <= 12 or not 1 <= shots <= 8192 or strategy not in ("inset", "outset"):
        raise ValueError("Requires 1..12 vertices, 1..8192 shots and strategy inset/outset")
    rng = np.random.default_rng(seed)
    remaining = list(range(n))
    selected, incumbent, steps = [], [], []
    while remaining:
        reduction = reduce_mis(graph[np.ix_(remaining, remaining)])
        selected.extend(remaining[j] for j in reduction["selected"])
        remaining = [remaining[j] for j in reduction["remaining"]]
        if not remaining:
            break
        kernel = graph[np.ix_(remaining, remaining)]
        sample = _informer(kernel, shots, rng)
        if sample is None:
            steps.append({"remaining": remaining, "status": "no_feasible_nonempty_sample"})
            break
        frequencies, best = sample
        candidate = selected + [remaining[j] for j in best]
        if len(candidate) > len(incumbent):
            incumbent = candidate
        i = int(np.argmax(frequencies) if strategy == "inset" else np.argmin(frequencies))
        vertex = remaining[i]
        steps.append({"remaining": remaining, "vertex": vertex, "strategy": strategy,
                      "frequency": float(frequencies[i]), "shots": shots})
        if strategy == "inset":
            selected.append(vertex)
            remaining = [v for v in remaining if v != vertex and not graph[vertex, v]]
        else:
            remaining = [v for v in remaining if v != vertex]
    result = sorted(max((selected, incumbent), key=len))
    if graph[np.ix_(result, result)].any():
        raise RuntimeError("Independent set reconstruction failed")
    edges = [(int(i), int(j)) for i, j in zip(*np.where(np.triu(graph, 1)))]
    masks = [(1 << i) | (1 << j) for i, j in edges]
    optimum = max(mask.bit_count() for mask in range(1 << n) if all(mask & edge != edge for edge in masks))
    return {"selected": result, "size": len(result), "exact_size": optimum, "gap": optimum-len(result),
            "independent": True, "steps": steps, "backend": "local_statevector_qaoa_p1",
            "seed": seed, "physical_qpu": False, "execution_authorized": False}
