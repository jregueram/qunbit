import json
import sqlite3
import unittest

from engines.quantum import strategic
from engines.quantum.physical import digest
from market_replay.qpu_runtime_study import audit, utc


class PhysicalRuntimeStudy(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE jobs (input_hash TEXT, created REAL, expires REAL,
            status TEXT, specs TEXT, job_id TEXT, backend TEXT, completed REAL, counts TEXT,
            provider_finished TEXT, used_seconds REAL)""")
        self.db.execute(strategic.SCHEMA)
        self.spec = {
            "energies": [0, 1, 2, 3], "probabilities": [1, 0, 0, 0],
            "last_close_utc": utc(0),
        }

    def add(self, job="A", specs=None, counts=None, **changes):
        specs = {"BTC": self.spec} if specs is None else specs
        row = dict(input_hash=digest(specs), created=10, expires=330, status="completed",
                   specs=json.dumps(specs), job_id=job, backend="ibm_fez", completed=20,
                   counts=json.dumps({a: {"00": 512} for a in specs} if counts is None else counts),
                   provider_finished=utc(19), used_seconds=3.0)
        row.update(changes)
        self.db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?)", tuple(row.values()))

    def snapshot(self):
        return audit(self.db, 400, repeats=1)

    def test_batch_is_one_latency_and_usage_but_checks_each_circuit(self):
        specs = {"BTC": self.spec, "ETH": self.spec}
        self.add(specs=specs, counts={"BTC": {"00": 512}, "ETH": {"01": 512}}, provider_finished=None)
        self.add("late", completed=410, provider_finished=utc(405))
        r = self.snapshot()
        self.assertEqual((r["archived_rows"], r["verified_jobs"], r["pending_at_cutoff"]), (1, 1, 1))
        self.assertEqual((r["measured_qpu_s"], r["jobs_without_provider_end"]), (3, 1))
        self.assertEqual(r["hp_elapsed_range_s"], [10, 10])
        self.assertEqual((r["total"]["shots"], r["total"]["raw_agree"], r["total"]["accepted_on_time"]), (1024, 1, 1))
        self.assertEqual(r["total"]["reasons"], {"accepted": 1, "not_classical_optimum": 1})

    def test_expiry_is_exclusive_and_unknown_usage_stays_missing(self):
        self.add(completed=330, status="expired", used_seconds=None)
        r = self.snapshot()
        self.assertEqual((r["total"]["accepted"], r["total"]["accepted_on_time"]), (1, 0))
        self.assertEqual(r["jobs_without_known_usage"], 1)
        self.assertIsNone(r["jobs"][0]["qpu_s"])

    def test_tampering_invalidates_the_entire_batch(self):
        self.add(input_hash="wrong")
        self.add("incomplete", specs={"BTC": self.spec, "ETH": self.spec}, counts={"BTC": {"00": 512}})
        self.add("wrong-shots", counts={"BTC": {"00": 511}})
        self.add("bad-date", provider_finished=utc(25))
        self.add("future-bar", specs={"BTC": dict(self.spec, last_close_utc=utc(11))})
        self.add("wrong-expiry", expires=331)
        r = self.snapshot()
        self.assertEqual(r["verified_jobs"], 0)
        self.assertEqual(sum(r["excluded_rows"].values()), 6)
        self.assertEqual(r["measured_qpu_s"], 18)
        self.assertIsNone(r["hp_elapsed_median_s"])

    def test_duplicated_provider_job_is_counted_once_as_unknown(self):
        self.add()
        self.add()
        r = self.snapshot()
        self.assertEqual(r["verified_jobs"], 0)
        self.assertEqual(r["excluded_rows"], {"identidad de trabajo duplicada": 2})
        self.assertEqual((r["measured_qpu_s"], r["jobs_without_known_usage"]), (0, 1))

    def test_weekly_fingerprint_includes_proposal_and_clock(self):
        spec = {"energies": list(range(8)), "probabilities": [1] + [0]*7}
        specs = {strategic.SYMBOL: spec}
        inputs = {"week_end": 0}
        key = strategic.fingerprint(inputs, specs)
        self.db.execute("INSERT INTO strategic_proposals VALUES(?,?,?,?,?,?,?)",
                        (key, 0, 1, 2, strategic.WEEK, json.dumps(inputs), json.dumps(specs)))
        self.add(specs=specs, counts={strategic.SYMBOL: {"000": 512}},
                 input_hash=key, expires=strategic.WEEK)
        self.assertEqual(self.snapshot()["cohorts"]["weekly"]["accepted_on_time"], 1)
        self.db.execute("UPDATE strategic_proposals SET inputs=?", (json.dumps(dict(inputs, extra=1)),))
        self.assertEqual(self.snapshot()["verified_jobs"], 0)


if __name__ == "__main__":
    unittest.main()
