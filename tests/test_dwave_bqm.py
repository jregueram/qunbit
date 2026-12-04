import copy
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from engines.quantum import dwave_bqm as dw
from engines.quantum import strategic


def weekly_row(*, allow_eth=True):
    history = {a: [100 + (t if i == 1 and allow_eth else -t) for t in range(40)]
               for i, a in enumerate(dw.ASSETS)}
    weights = [0.05, 0.0, 0.20]
    problem = dw.allocation_problem(history, weights)
    inputs = {"week_end": 0, "source": "fixture-local", "version": strategic.VERSION,
              "problem": problem, "history": history, "current_weights": weights}
    specs = {strategic.SYMBOL: {"model": strategic.VERSION, "energies": problem["energies"],
                                "probabilities": [0.125] * 8, "gamma": 0.9, "beta": 0.2}}
    return {"input_hash": strategic.fingerprint(inputs, specs), "week_end": 0, "known_at": 1,
            "recorded_at": 2, "expires": strategic.WEEK, "inputs": json.dumps(inputs),
            "specs": json.dumps(specs)}


class DWaveBQMTests(unittest.TestCase):
    def test_quadratic_needs_only_three_variables(self):
        desired = [0.5 + (s & 1) - 0.25 * ((s >> 1) & 1) + 2.0 * (s & 5 == 5) for s in range(8)]
        model = dw.qubo(desired)
        self.assertEqual(set(model["linear"]), set(dw.BITS))
        for i in range(8):
            bits = {k: (i >> j) & 1 for j, k in enumerate(dw.BITS)}
            self.assertEqual(dw.model_energy(model, bits), desired[i])

    def test_independent_minimum_over_auxiliary_and_infeasible_gap(self):
        for a in (-2.0, 1.5):
            desired = [0.25, 0.2, 0.7, 0.0, 1.0, 1.1, 0.125, a]
            model = dw.qubo(desired)
            for i, target in enumerate(desired):
                bits = {x: (i >> j) & 1 for j, x in enumerate(dw.BITS)}
                energies = [dw.model_energy(model, {**bits, dw.AUX: z}) for z in (0, 1)]
                self.assertAlmostEqual(min(energies), target)
                self.assertGreater(max(energies), max(desired))
                self.assertEqual(energies.index(min(energies)), bits["x0"] * bits["x1"])

    def test_bit_to_portfolio_map_and_reconstruction(self):
        data = dw.from_row(weekly_row())
        self.assertEqual(data["assets"], ["BTC", "ETH", "PAXG"])
        self.assertEqual([s["state"] for s in data["states"] if s["feasible"]], [0, 2])
        self.assertEqual(data["states"][5]["weights"], [0.10, 0.0, 0.30])
        self.assertEqual(data["states"][2]["weights"], [0.0, 0.10, 0.0])
        self.assertNotIn("history", dw.strategic.canonical(data))

    def test_rejects_hash_and_economic_forgery(self):
        row = weekly_row()
        with self.assertRaises(ValueError):
            dw.from_row({**row, "input_hash": "0" * 64})
        inputs, specs = map(json.loads, (row["inputs"], row["specs"]))
        inputs["problem"]["allowed"][0] = True
        with self.assertRaisesRegex(ValueError, "restricciones"):
            dw.from_row({**row, "input_hash": strategic.fingerprint(inputs, specs), "inputs": json.dumps(inputs)})

    def test_readonly_export_and_new_file(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)
            db = sqlite3.connect(path / "qpu-evidence.sqlite3")
            try:
                row = weekly_row()
                with db:
                    db.execute(strategic.SCHEMA)
                    db.execute("INSERT INTO strategic_proposals VALUES(?,?,?,?,?,?,?)", tuple(row.values()))
                first = dw.export(path)
                self.assertEqual(first, dw.export(path, row["input_hash"]))
                self.assertEqual(first["bqm_sha256"], dw.digest(first["bqm"]))
                with self.assertRaises(ValueError):
                    dw.export(path, "missing")
                dst = path / "manifest.json"
                dw.write_new(dst, b"stored")
                with self.assertRaises(FileExistsError):
                    dw.write_new(dst, b"changed")
                self.assertEqual(dst.read_bytes(), b"stored")
                self.assertEqual(db.execute("SELECT COUNT(*) FROM strategic_proposals").fetchone()[0], 1)
            finally:
                db.close()

    @unittest.skipUnless(importlib.util.find_spec("dimod"), "Ocean dimod is optional on the trading host")
    def test_ocean_exact_solver_counts_and_declared_origin(self):
        import dimod

        model = dw.from_row(weekly_row(allow_eth=False))
        solutions = dimod.ExactSolver().sample(dw.ocean_bqm(model))
        envelope = {k: model[k] for k in ("bqm_sha256", "proposal_sha256", "manifest_sha256")}
        envelope["sampleset"] = solutions.to_serializable()
        envelope["declared_sampler"] = "classical"
        result = dw.review(model, json.loads(json.dumps(envelope)))
        self.assertEqual(result["portfolio_counts_after_aux_check"], [1] * 8)
        self.assertEqual(result["auxiliary_violations"], 8)
        self.assertEqual(result["infeasible_allocations"], 7)
        self.assertEqual(result["feasible_reads"], 1)
        self.assertEqual(result["total_reads"], 16)
        self.assertGreaterEqual(result["optimal_reads"], 1)
        for label in ("qpu", "hybrid"):
            self.assertFalse(dw.review(model, {**envelope, "declared_sampler": label})["hardware_origin_verified"])
        with self.assertRaises(ValueError):
            dw.review(model, {**envelope, "proposal_sha256": "wrong"})
        with self.assertRaises(ValueError):
            dw.review(model, {**envelope, "declared_sampler": "unknown"})
        solutions.record.energy += 2
        with self.assertRaisesRegex(ValueError, "energía"):
            dw.inspect_samples(model, solutions)
        forged = copy.deepcopy(model)
        forged["bqm"]["offset"] += 1
        with self.assertRaises(ValueError):
            dw.ocean_bqm(forged)


if __name__ == "__main__":
    unittest.main()
