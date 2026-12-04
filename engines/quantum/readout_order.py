"""Compare the sample mode with the exact minimum when classical bit order is unknown."""

import math


def invariant_agreement(energies, counts, shots):
    """Return a conclusion only if every permutation of the measured bits agrees.

    Permutations preserve Hamming weight and reach every state of that weight.
    This tests the observed mode; it is not a test of statistical significance.
    """
    size = len(energies)
    if size not in (4, 8) or not all(
        type(energy) in (int, float) and math.isfinite(energy) for energy in energies
    ):
        raise ValueError("Se necesitan cuatro u ocho energías finitas.")
    width = (size - 1).bit_length()
    if (
        type(shots) is not int
        or shots <= 0
        or not isinstance(counts, dict)
        or not counts
        or any(
            not isinstance(key, str)
            or len(key) != width
            or set(key) - {"0", "1"}
            or type(number) is not int
            or number < 0
            for key, number in counts.items()
        )
        or sum(counts.values()) != shots
    ):
        raise ValueError("El histograma no acredita los estados y disparos esperados.")

    peak = max(counts.values())
    modes = [key for key, number in counts.items() if number == peak]
    if len(modes) != 1:
        return None
    weight = modes[0].count("1")
    minimum = min(energies)
    possible = {
        energy == minimum
        for state, energy in enumerate(energies)
        if state.bit_count() == weight
    }
    return possible.pop() if len(possible) == 1 else None
