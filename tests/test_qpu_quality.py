import json
import unittest
from datetime import datetime
from itertools import pairwise, product

from engines.quantum.audit_decision import REPORT, analyze, objective, probabilities
from engines.quantum.decision_quality import evaluate_readout, pair_pvalue
from engines.quantum.physical import digest


class PhysicalQuality(unittest.TestCase):
    def test_beta_three_qubit_receipt_exact_inputs_and_full_readout(self):
        stored = json.loads(
            REPORT.with_name("QPU_BETA_RUN.json").read_text(encoding="utf-8")
        )
        self.assertEqual(stored["job_id"], "dc8epjsqtr3c73be7030")
        self.assertFalse(stored["simulator"])
        self.assertEqual(stored["qubits"], 3)
        self.assertEqual(stored["confirmed_paper_fills"], 0)
        self.assertLess(
            datetime.fromisoformat(stored["received_utc"]),
            datetime.fromisoformat(stored["expires_utc"]),
        )
        self.assertEqual(digest(stored["inputs"]), stored["input_sha256"])
        expected = {"gate:USELESS_USDT": None, "kraken:PONSUSD": 0}
        for sample in stored["public_inputs"]:
            key = sample["market_key"]
            s = stored["inputs"][key]
            bars = sample["bars"]
            self.assertEqual(len(bars), 32)
            self.assertEqual(
                digest(
                    [
                        s["model_name"],
                        s["model_version"],
                        s["targets_pct"],
                        key,
                        sample["history_source"],
                        bars,
                    ]
                ),
                s["hash"],
            )
            self.assertTrue(all(b[0] - a[0] == 300 for a, b in pairwise(bars)))
            created = datetime.fromisoformat(stored["created_utc"]).timestamp()
            self.assertTrue(all(end <= known <= created for end, _, known in bars))
            returns = [b[1] / a[1] - 1 for a, b in pairwise(bars)]
            _, energies = objective(returns, s["targets_pct"])
            for measured, archived in zip(energies, s["energies"], strict=True):
                self.assertAlmostEqual(measured, archived, places=11)
            ideal = probabilities(energies, 3, s["gamma"], s["beta"])
            for measured, archived in zip(ideal, s["probabilities"], strict=True):
                self.assertAlmostEqual(measured, archived, places=11)
            result = evaluate_readout(
                s["energies"],
                s["probabilities"],
                stored["counts"][key],
                stored["shots_per_asset"],
                batch_assets=len(expected),
                targets=s["targets_pct"],
            )
            self.assertEqual(result, stored["quality"][key])
            self.assertEqual(result["target_pct"], expected[key])

    def test_sealed_physical_job_replays_and_mutated_bars_are_rejected(self):
        stored = json.loads(REPORT.read_text(encoding="utf-8"))
        self.assertEqual(stored, analyze(stored["inputs"]))
        self.assertEqual(stored["inputs"]["job_id"], "dc8ecm1h8vic73c93lp0")
        self.assertEqual((stored["accepted"], stored["assets_evaluated"]), (2, 4))
        for asset, target in {"BTC": 0, "ETH": 0, "EUR": None, "USD": None}.items():
            self.assertEqual(stored["results"][asset]["quality"]["target_pct"], target)
        stored["inputs"]["bars"]["ETH"][0][1] *= 1.01
        with self.assertRaisesRegex(ValueError, "huella"):
            analyze(stored["inputs"])

    def test_exact_conditional_probabilities_by_exhaustive_binary_enumeration(self):
        for n in range(1, 9):
            sequences = list(product([0, 1], repeat=n))
            for successes in range(n + 1):
                distance = abs(2 * successes - n)
                tail = sum(abs(2 * sum(s) - n) >= distance for s in sequences) / len(
                    sequences
                )
                self.assertAlmostEqual(pair_pvalue(successes, n - successes), tail)

    def test_winner_must_solve_the_energy_objective_and_beat_uniform(self):
        ideal = [0.8, 0.1, 0.05, 0.05]
        counts = {"00": 410, "01": 52, "10": 25, "11": 25}
        good = evaluate_readout([0, 0.2, 0.4, 0.7], ideal, counts, 512)
        self.assertTrue(good["accepted"])
        self.assertEqual(good["target_pct"], 0)
        self.assertEqual(good["relabels_until_tie_or_flip"], 179)
        bad = evaluate_readout([0.2, 0, 0.4, 0.7], ideal, counts, 512)
        self.assertEqual(bad["reason"], "not_classical_optimum")
        self.assertIsNone(bad["target_pct"])
        flat = evaluate_readout([0, 0, 0, 0], ideal, counts, 512)
        self.assertEqual(flat["reason"], "no_energy_gain")

    def test_overlap_noise_upper_bound_and_legacy_histograms(self):
        self.assertEqual(
            evaluate_readout(
                [0, 0.2, 0.4, 0.6], [0.51, 0.49, 0, 0], {"00": 262, "01": 250}, 512
            )["reason"],
            "mode_unresolved",
        )
        noisy = evaluate_readout(
            [0, 0.2, 0.4, 0.6], [0.99, 0.01, 0, 0], {"00": 425, "01": 87}, 512
        )
        self.assertLess(noisy["tv_distance"], 0.2)
        self.assertGreater(noisy["tv_upper"], 0.2)
        self.assertEqual(noisy["reason"], "distribution_mismatch")
        for counts, shots in [
            ({}, 512),
            ({"000": 512}, 512),
            ({"00": True}, 1),
            ({"00": -1, "01": 513}, 512),
        ]:
            self.assertFalse(
                evaluate_readout([0, 0.2, 0.4, 0.6], [0.51, 0.49, 0, 0], counts, shots)[
                    "accepted"
                ]
            )
        eight = evaluate_readout(
            [8, 7, 6, 5, 4, 0, 2, 1], [0, 0, 0, 0, 0, 1, 0, 0], {"101": 512}, 512
        )
        self.assertTrue(eight["accepted"])
        self.assertEqual(eight["target_pct"], 8)
        self.assertFalse(
            evaluate_readout(
                [0, 0.2, 0.4, 0.6],
                [0.51, 0.49, 0, 0],
                {"00": 512},
                512,
                targets=[0, 1, 2, 4],
            )["accepted"]
        )
