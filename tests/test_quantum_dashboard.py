from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from backend.quantum_dashboard import enrich
from engines.quantum import belenos_live, provider_live


class PhysicalDashboardTests(unittest.TestCase):
    def test_inventory_does_not_imply_access_or_receipts(self):
        with TemporaryDirectory() as temp:
            path = Path(temp)
            row = {"provider": "Quandela Cloud"}
            data = enrich({"as_of": 3, "inventory": [row]}, path)
            self.assertIsNone(row["jobs_by_state"])
            self.assertIsNone(row["history"]["measurement"])
            self.assertEqual(data["physical_learning"]["trained_samples"], 0)
            self.assertFalse(any(path.iterdir()))
            self.assertFalse(next(r for r in data["inventory"] if r["provider"] == "IonQ")["direct_hardware_adapter"])

    def test_job_counts_respect_provider_and_report_time(self):
        with TemporaryDirectory() as temp:
            path = Path(temp)
            db = belenos_live.connect(path)
            with db:
                belenos_live.initialize(db)
                provider_live.initialize(db)
                db.executemany("INSERT INTO provider_submissions VALUES(?,?,?,?,?,?,?)", [
                    ("IQM Resonance", "a", 1, "failed", "1", "garnet", None),
                    ("IQM Resonance", "b", 9, "pending", "2", "garnet", None),
                    ("Open Quantum", "a", 2, "pending", "3", "other", None)])
            db.close()
            rows = [{"provider": p} for p in ("IQM Resonance", "Open Quantum", "Quandela Cloud")]
            enrich({"as_of": 3, "inventory": rows}, path)
            self.assertEqual([r["jobs_by_state"] for r in rows[:3]], [{"failed": 1}, {"pending": 1}, {}])
