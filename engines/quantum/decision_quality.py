"""Statistical quality of physical counts for a known finite exposure objective."""

import math
from functools import lru_cache

TARGETS_BY_DIMENSION = {4: (0, 4, 8, 12), 8: (0, 1, 2, 4, 6, 8, 10, 12)}
FAMILY_ALPHA = 0.05
MAX_TV = 0.20


@lru_cache(maxsize=2048)
def pair_pvalue(winner_count, runner_count):
    """Exact two-sided conditional test of equal probabilities for two bins."""
    n = winner_count + runner_count
    largest = max(winner_count, runner_count)
    term = math.comb(n, largest)
    tail = term
    for k in range(largest, n):
        term = term * (n - k) // (k + 1)
        tail += term
    return min(1.0, (2 * tail) / (1 << n))


def evaluate_readout(
    energies,
    ideal_probabilities,
    counts,
    shots,
    *,
    batch_assets=4,
    targets=None,
    state_indices=False,
    model_version=None,
):
    """Require a reproducible best state and evidence of objective improvement.

    The three confidence budgets apply jointly to all circuits in one batch.
    The tests concern independent readouts from a stationary distribution.
    Prices, future returns, device drift and cross-job selection fall outside
    those assumptions. All quantities of energy are in objective units.
    """
    invalid = {
        "accepted": False,
        "reason": "invalid_readout",
        "state" if state_indices else "target_pct": None,
    }
    if not isinstance(energies, (list, tuple)) or not isinstance(
        ideal_probabilities, (list, tuple)
    ):
        return invalid
    dimension = len(energies)
    default_targets = TARGETS_BY_DIMENSION.get(dimension)
    if (
        default_targets is None
        or len(ideal_probabilities) != dimension
        or type(shots) is not int
        or not 1 <= shots <= 16384
        or type(batch_assets) is not int
        or batch_assets < 1
        or not isinstance(counts, dict)
    ):
        return invalid
    from agents.quantum_allocation import AUTONOMOUS_TARGETS
    if model_version == 3 and dimension == 8 and isinstance(targets, (list, tuple)) and tuple(targets) == AUTONOMOUS_TARGETS:
        default_targets = AUTONOMOUS_TARGETS
    if model_version == 3 and default_targets != AUTONOMOUS_TARGETS:
        return invalid
    if targets is not None and (
        state_indices
        or not isinstance(targets, (list, tuple))
        or tuple(targets) != default_targets
    ):
        return invalid
    targets = default_targets
    if not all(
        type(v) in (float, int) and math.isfinite(v)
        for v in (*energies, *ideal_probabilities)
    ):
        return invalid
    if any(v < 0 or v > 1 for v in ideal_probabilities) or not math.isclose(
        sum(ideal_probabilities), 1.0, abs_tol=1e-8
    ):
        return invalid
    bits = dimension.bit_length() - 1
    labels = [format(i, f"0{bits}b") for i in range(dimension)]
    if (
        set(counts).difference(labels)
        or any(type(c) is not int or c < 0 for c in counts.values())
        or sum(counts.values()) != shots
    ):
        return invalid
    values = [counts.get(label, 0) for label in labels]
    ranked = sorted(range(dimension), key=lambda i: (-values[i], i))
    winner, second = ranked[:2]
    exact = min(range(dimension), key=lambda i: (energies[i], i))
    uniform = math.fsum(energies) / dimension
    estimated = [n / shots for n in values]
    expected = math.fsum(p * e for p, e in zip(estimated, energies, strict=True))
    tv = (
        math.fsum(
            abs(p - q) for p, q in zip(estimated, ideal_probabilities, strict=True)
        )
        / 2
    )
    family_part = FAMILY_ALPHA / 3
    # All unordered pairs are protected because the candidate mode is selected
    # after seeing the counts. The strongest rival has the largest p-value.
    pair_p = pair_pvalue(values[winner], values[second])
    pair_adjusted = min(1.0, pair_p * batch_assets * math.comb(dimension, 2))
    # TV equals the maximum over subsets of the signed probability deviation.
    # One-sided Hoeffding + union over every nontrivial subset bounds the true
    # physical-to-ideal TV, including finite-sample error around the histogram.
    subsets = (1 << dimension) - 2
    tv_radius = math.sqrt(math.log(subsets * batch_assets / family_part) / (2 * shots))
    span = max(energies) - min(energies)
    energy_radius = span * math.sqrt(math.log(batch_assets / family_part) / (2 * shots))
    tv_upper = min(1.0, tv + tv_radius)
    expected_upper = min(max(energies), expected + energy_radius)
    if pair_adjusted > family_part:
        reason = "mode_unresolved"
    elif winner != exact:
        reason = "not_classical_optimum"
    elif tv_upper > MAX_TV:
        reason = "distribution_mismatch"
    elif expected_upper >= uniform:
        reason = "no_energy_gain"
    else:
        reason = "accepted"
    difference = values[winner] - values[second]
    sorted_energies = sorted(energies)
    selected = (
        {
            "state": winner if reason == "accepted" else None,
            "modal_state": winner,
            "exact_state": exact,
            "ideal_modal_state": max(
                range(dimension), key=ideal_probabilities.__getitem__
            ),
        }
        if state_indices
        else {
            "target_pct": targets[winner] if reason == "accepted" else None,
            "modal_target_pct": targets[winner],
            "exact_target_pct": targets[exact],
            "ideal_modal_target_pct": targets[
                max(range(dimension), key=ideal_probabilities.__getitem__)
            ],
        }
    )
    return {
        "accepted": reason == "accepted",
        "reason": reason,
        **selected,
        "probabilities": estimated,
        "mode_gap": difference / shots,
        "relabels_until_tie_or_flip": (difference + 1) // 2,
        "pair_pvalue": pair_p,
        "pair_pvalue_adjusted": pair_adjusted,
        "test_family_alpha": FAMILY_ALPHA,
        "test_alpha_per_family": family_part,
        "tv_distance": tv,
        "tv_upper": tv_upper,
        "tv_limit": MAX_TV,
        "exact_energy": energies[exact],
        "objective_gap": sorted_energies[1] - sorted_energies[0],
        "modal_energy_regret": energies[winner] - energies[exact],
        "ideal_expected_energy": math.fsum(
            p * e for p, e in zip(ideal_probabilities, energies, strict=True)
        ),
        "physical_expected_energy": expected,
        "energy_upper": expected_upper,
        "uniform_energy": uniform,
        "qubits": bits,
        "shots": shots,
        "batch_assets": batch_assets,
    }
