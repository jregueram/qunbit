import itertools
import math
import unittest

from engines.quantum.readout_order import invariant_agreement


class PhysicalReadoutOrder(unittest.TestCase):
    def test_equivalent_to_exhaustively_relabelling_the_wires(self):
        for width in (2, 3):
            for optimum in range(2**width):
                energies = [int(i != optimum) for i in range(2**width)]
                for raw in range(2**width):
                    label = format(raw, f"0{width}b")
                    possible = {
                        int("".join(bits), 2) == optimum
                        for bits in itertools.permutations(label)
                    }
                    expected = possible.pop() if len(possible) == 1 else None
                    self.assertIs(
                        invariant_agreement(energies, {label: 1024}, 1024), expected
                    )

    def test_equal_energy_states_are_legitimate_optima_and_tied_modes_have_no_verdict(
        self,
    ):
        energies = [4, 1, 1, 3, 1, 2, 2, 5]
        self.assertIs(
            invariant_agreement(energies, {"001": 513, "010": 511}, 1024), True
        )
        self.assertIsNone(invariant_agreement(energies, {"001": 512, "010": 512}, 1024))

    def test_rejects_unverified_histograms(self):
        for counts in (
            {"0": 1024},
            {"0x": 1024},
            {"00": True},
            {"00": 1000},
            {"00": 1025, "11": -1},
            {},
        ):
            with self.subTest(counts=counts), self.assertRaises(ValueError):
                invariant_agreement([0, 1, 2, 3], counts, 1024)
        with self.assertRaises(ValueError):
            invariant_agreement([0, 1, 2, math.nan], {"00": 1024}, 1024)
