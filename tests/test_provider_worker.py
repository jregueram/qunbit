import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from engines.quantum import provider_live as live
from engines.quantum.belenos_live import connect, publish_opportunity
from engines.quantum.iqm_free import _live_counts
from engines.quantum.physical import digest
from engines.quantum.provider_worker import tick


class Device:
    def __init__(self, backend):
        self.backend = backend
        self.job = str(uuid4())
        self.sent = []
        self.free = True

    def get(self):
        return self

    def readiness(self):
        return {
            "ready": self.free,
            "platform_status": "available",
            "backend": self.backend,
        }

    def submit(self, spec, shots, *, pre_create=None):
        if pre_create and not pre_create(self.backend):
            from engines.quantum.open_quantum import OpenQuantumUnavailable

            raise OpenQuantumUnavailable("preflight")
        self.sent.append((spec, shots))
        return {"job_id": self.job, "backend": self.backend}

    def poll(self, job_id, backend):
        assert (job_id, backend) == (self.job, self.backend)
        return {"state": "completed", "counts": {"00": 512}}


class QuorumWorker(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.now = 100
        self.spec = {
            "energies": [0, 0.2, 0.4, 0.6],
            "probabilities": [1.0, 0, 0, 0],
            "targets_pct": [0, 4, 8, 12],
            "gamma": 0.4,
            "beta": 0.1,
        }
        self.key = digest(["BTC", "sell", self.spec])
        publish_opportunity(
            self.directory, self.key, "BTC", "sell", 100, 405, self.spec
        )
        self.providers = {
            live.IQM: Device("garnet"),
            live.OPEN: Device(str(uuid4())),
            "Quandela Cloud": Device("qpu:belenos"),
        }
        (self.directory / "quantum-policy.json").write_text(
            json.dumps({"decision_quorum": "all_four"})
        )
        with (
            closing(sqlite3.connect(self.directory / "qpu-evidence.sqlite3")) as db,
            db,
        ):
            db.execute(
                "CREATE TABLE jobs (status,backend,specs,counts,completed,created,expires,job_id)"
            )

    def test_ibm_only_sends_matching_live_forecast(self):
        from engines.quantum.provider_worker import shared_ibm_offers
        valid = ("match", 405, {"BTC": self.spec}, 100, True)
        changed = ("changed", 405, {"BTC": dict(self.spec, beta=0.2)}, 100, True)
        self.assertEqual(shared_ibm_offers(self.directory, [changed, valid], 100), [valid])
        self.assertEqual(shared_ibm_offers(self.directory, [valid], 320), [])

    def test_expired_input_never_starts_job(self):
        row = tick(self.directory, live.OPEN, self.providers, lambda: 400)
        self.assertFalse(row.get("job_id"))
        self.assertFalse(self.providers[live.OPEN].sent)

    def ibm(self):
        with (
            closing(sqlite3.connect(self.directory / "qpu-evidence.sqlite3")) as db,
            db,
        ):
            db.execute(
                "INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?)",
                (
                    "pending",
                    "ibm_physical_fixture",
                    json.dumps({"BTC": self.spec}),
                    None,
                    None,
                    100,
                    405,
                    "fixture",
                ),
            )

    def step(self, name):
        return tick(self.directory, name, self.providers, lambda: self.now)

    def test_strict_all_four_checks_single_opportunity_and_exact_receipt(self):
        # No IBM job and no Belenos receipt. Their timings do not gate these requests.
        result = self.step(live.OPEN)
        self.assertEqual(result["job_id"], self.providers[live.OPEN].job)
        self.assertEqual(self.step(live.IQM)["job_id"], self.providers[live.IQM].job)
        self.now = 185
        self.assertTrue(self.step(live.IQM)["accepted"])
        self.assertTrue(self.step(live.OPEN)["accepted"])
        self.step(live.OPEN)
        opportunity = (self.key, 405, self.spec)
        votes = live.applicable(self.directory, opportunity, "BTC", "sell", self.now)
        self.assertEqual(
            {(v["provider"], v["target_pct"], v["detections"]) for v in votes},
            {(live.OPEN, 0, 512), (live.IQM, 0, 512)},
        )
        self.assertEqual(votes[0]["input_hash"], self.key)
        for t in (101, 405):
            self.assertFalse(
                live.applicable(self.directory, opportunity, "BTC", "sell", t)
            )
        self.assertFalse(
            live.applicable(self.directory, opportunity, "BTC", "buy", self.now)
        )
        self.assertEqual(len(self.providers[live.OPEN].sent), 1)

    def test_quota_block_or_too_late_never_submits(self):
        self.providers[live.OPEN].free = False
        self.assertFalse(self.step(live.OPEN)["ready"])
        self.assertFalse(self.providers[live.OPEN].sent)
        self.assertTrue(self.step(live.IQM)["job_id"])
        self.now = 400
        self.providers[live.OPEN].free = True
        self.assertFalse(self.step(live.OPEN).get("job_id"))

    def test_parallel_slow_quote_does_not_hold_other_provider_or_double_submit(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        started,release = Event(),Event()
        original = self.providers[live.OPEN].readiness
        def delayed():
            started.set()
            if not release.wait(5):
                raise TimeoutError("Another provider blocked the independent worker")
            return original()
        self.providers[live.OPEN].readiness = delayed
        with ThreadPoolExecutor(2) as pool:
            slow=pool.submit(self.step,live.OPEN)
            try:
                self.assertTrue(started.wait(3))
                fast=pool.submit(self.step,live.IQM).result(timeout=3)
                self.assertTrue(fast["job_id"])
                self.assertFalse(slow.done())
            finally:
                release.set()
            self.assertTrue(slow.result(timeout=3)["job_id"])
        with closing(connect(self.directory)) as db:
            keys=db.execute("SELECT provider,input_hash FROM provider_submissions").fetchall()
        self.assertEqual({(r[0],r[1]) for r in keys},{(live.OPEN,self.key),(live.IQM,self.key)})
        self.step(live.OPEN)
        self.step(live.IQM)
        self.assertEqual([len(self.providers[n].sent) for n in (live.OPEN,live.IQM)],[1,1])

    def test_provider_timestamp_is_receipt_time_after_network_call(self):
        self.ibm()
        with patch("engines.quantum.provider_worker.can_reserve", return_value=True):
            self.step(live.OPEN)
        self.now = 410
        received = self.step(live.OPEN)
        self.assertFalse(received["accepted"])
        self.assertFalse(
            live.applicable(
                self.directory, (self.key, 405, self.spec), "BTC", "sell", 401
            )
        )

    def test_decoding_arbitrary_register_order_and_partial_counts(self):
        p = {
            "shots": 512,
            "circuits": [
                {
                    "metadata": {
                        "qunbit_starter": 1,
                        "qpu": "garnet",
                        "width": 3,
                        "shots": 512,
                    }
                }
            ],
        }
        batch = [
            {
                "measurement_keys": ["meas_3_0_1", "meas_3_0_2", "meas_3_0_0"],
                "counts": {"001": 510, "010": 2},
            }
        ]
        self.assertEqual(
            _live_counts("garnet", p, batch)["counts"], {"001": 510, "100": 2}
        )
        batch[0]["counts"]["001"] = 509
        self.assertEqual(_live_counts("garnet", p, batch)["state"], "failed")
