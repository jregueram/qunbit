import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engines.quantum import paper_limits, provider_live as live
from engines.quantum.belenos_live import publish_opportunity
from engines.quantum.physical import digest
from engines.quantum.provider_worker import tick
from engines.quantum.quafu_classic import QuafuClassic


class FixtureSQC:
    def readiness(self):
        return {"ready": True, "backend": "Dongling"}

    def submit(self, spec, shots):
        assert shots == 1024 and len(spec["probabilities"]) == 8
        return dict(job_id="125", backend="Dongling", circuit_sha256="a" * 64)

    def poll(self, job, backend):
        assert job == "125" and backend == "Dongling"
        return dict(
            state="completed",
            counts={"000": 1024},
            chip_echoed=True,
            circuit_echo_sha256="a" * 64,
        )


class QuafuPhysical(unittest.TestCase):
    def test_numeric_physical_live_vote_and_temporal_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            spec = dict(
                energies=[0] + [1] * 7,
                probabilities=[1] + [0] * 7,
                targets_pct=[0, 1, 2, 4, 6, 8, 10, 12],
                gamma=0.4,
                beta=0.1,
            )
            key = digest(["BTC", "buy", spec])
            publish_opportunity(
                directory,
                key,
                "BTC",
                "buy",
                100,
                405,
                spec,
                speculative=False,
                edge=1,
                cost=0.001,
            )
            adapters = {live.QUAFU: FixtureSQC()}
            self.assertEqual(
                tick(directory, live.QUAFU, adapters, lambda: 101)["job_id"], "125"
            )
            self.assertTrue(
                tick(directory, live.QUAFU, adapters, lambda: 110)["accepted"]
            )
            opportunity = (key, 405, spec)
            readings = live.applicable(directory, opportunity, "BTC", "buy", 111)
            self.assertEqual(
                [(r["provider"], r["target_pct"], r["detections"]) for r in readings],
                [(live.QUAFU, 0, 1024)],
            )
            self.assertEqual(len(paper_limits.quorum(readings, False)["missing"]), 4)
            self.assertFalse(
                live.applicable(directory, opportunity, "BTC", "sell", 111)
            )
            self.assertFalse(live.applicable(directory, opportunity, "BTC", "buy", 405))

    def test_rejects_wire_order_ambiguity_and_wrong_histogram_size(self):
        spec = dict(
            energies=[1, 0, 1, 1, 1, 1, 1, 1],
            probabilities=[0, 1, 0, 0, 0, 0, 0, 0],
            targets_pct=[0, 1, 2, 4, 6, 8, 10, 12],
        )
        self.assertFalse(
            live.quality(spec, {"001": 1024}, provider=live.QUAFU)["accepted"]
        )
        self.assertFalse(
            live.quality(spec, {"001": 512}, provider=live.QUAFU)["accepted"]
        )

    def test_classic_catalog_never_marks_free_eligibility(self):
        with patch.dict("os.environ", {"QUNBIT_QUAFU_CLASSIC_TOKEN": "fixture"}):
            result = QuafuClassic(
                lambda token: {
                    "status": 200,
                    "data": [{"system_name": "ScQ-P10", "status": "Online"}],
                }
            ).readiness()
        self.assertEqual(result["mode"], "catalog")
        self.assertFalse(result["ready"])
        self.assertIn("ScQ-P10", result["reason"])
