import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from uuid import UUID

from engines.quantum import free_pool as pool
from engines.quantum import strategic


class WeeklyProviderComparison(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.spec = {
            "energies": [1, 0, 2, 3, 5, 6, 8, 9],
            "probabilities": [0.125] * 8,
            "beta": 0.3,
            "gamma": 0.9,
        }
        inputs, specs = (
            {"week_end": 0},
            {strategic.SYMBOL: dict(self.spec, model=strategic.VERSION)},
        )
        self.key = strategic.fingerprint(inputs, specs)
        self.ibm = self.base / "qpu-evidence.sqlite3"
        with closing(sqlite3.connect(self.ibm)) as db, db:
            db.execute(strategic.SCHEMA)
            db.execute(
                "INSERT INTO strategic_proposals VALUES(?,?,?,?,?,?,?)",
                (
                    self.key,
                    0,
                    10,
                    11,
                    strategic.WEEK,
                    json.dumps(inputs),
                    json.dumps(specs),
                ),
            )
            db.execute("""CREATE TABLE jobs(input_hash, specs, counts, backend, job_id, completed,
                                          created, expires, status, provider_finished)""")
            db.execute(
                "INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    self.key,
                    json.dumps(specs),
                    json.dumps({strategic.SYMBOL: {"001": 384, "100": 128}}),
                    "ibm_fez",
                    "ibm-test",
                    22,
                    12,
                    strategic.WEEK,
                    "completed",
                    pool.stamp(20),
                ),
            )
        self.folder = self.base / "qpu-multiproveedor"
        pool.journal(self.folder)
        self.external = self.folder / "evidence.sqlite3"
        with closing(sqlite3.connect(self.external)) as db, db:
            db.execute(
                """INSERT INTO work(provider,input_hash,instrument,weekly,expires,spec,
                       created,state,job_id,backend,received,counts,last_attempt)
                       VALUES(?,?,?,1,?,?,?,'received',?,?,?,?,?)""",
                (
                    "IQM Resonance",
                    self.key,
                    "Cartera semanal",
                    strategic.WEEK,
                    json.dumps(self.spec),
                    13,
                    str(UUID(int=1)),
                    "garnet",
                    19,
                    json.dumps({"001": 128, "100": 384}),
                    13,
                ),
            )

    def report(self):
        sections = pool.weekly_comparison(self.base)
        self.assertEqual(len(sections), 1)
        return sections[0]

    def test_distance_and_exclusive_deadline_apply_to_both_providers(self):
        result = self.report()
        self.assertEqual([x["mediciones"] for x in result["trabajos"]], [512, 512])
        self.assertEqual([x["estado_modal"] for x in result["trabajos"]], [1, 4])
        self.assertEqual(
            [x["estado_optimo_clasico"] for x in result["trabajos"]], [1, 1]
        )
        self.assertEqual(
            [x["lecturas_del_modo"] for x in result["trabajos"]], [384, 384]
        )
        self.assertEqual(
            [x["distancia_tv_al_ideal"] for x in result["trabajos"]], [0.75, 0.75]
        )
        self.assertEqual(result["excluidos"], [])
        (pair,) = result["comparaciones"]
        self.assertEqual(pair["proveedores"], ["IBM Quantum", "IQM Resonance"])
        self.assertEqual(pair["distancia_tv"], 0.5)
        self.assertTrue(pair["ambos_a_tiempo"])
        lo, hi = pair["intervalo_tv_95"]
        self.assertAlmostEqual(lo, 0.306, places=3)
        self.assertAlmostEqual(hi, 0.694, places=3)
        with closing(sqlite3.connect(self.ibm)) as db, db:
            db.execute("UPDATE jobs SET completed=expires, status='expired'")
        result = self.report()
        self.assertEqual([x["a_tiempo"] for x in result["trabajos"]], [False, True])
        self.assertFalse(result["comparaciones"][0]["ambos_a_tiempo"])
        self.assertEqual(result["comparaciones"][0]["distancia_tv"], 0.5)
        with closing(sqlite3.connect(self.external)) as db, db:
            db.execute("UPDATE work SET received=expires, state='late'")
        self.assertEqual(
            [x["a_tiempo"] for x in self.report()["trabajos"]], [False, False]
        )

    def test_valid_external_readout_can_precede_any_ibm_execution(self):
        with closing(sqlite3.connect(self.ibm)) as db, db:
            db.execute("DROP TABLE jobs")
        result = self.report()
        self.assertEqual(
            [x["proveedor"] for x in result["trabajos"]], ["IQM Resonance"]
        )
        self.assertEqual(result["comparaciones"], [])

    def test_external_mismatches_do_not_enter_a_pair(self):
        cases = {
            "spec": json.dumps(dict(self.spec, gamma=1.1)),
            "counts": json.dumps({"001": 1024}),
            "expires": strategic.WEEK + 1,
            "received": 12,
            "state": "late",
            "created": 10,
            "backend": "simulator",
            "provider": "IBM Quantum",
            "job_id": "",
        }
        for field, value in cases.items():
            with (
                self.subTest(field=field),
                closing(sqlite3.connect(self.external)) as db,
                db,
            ):
                previous = db.execute(f"SELECT {field} FROM work").fetchone()[0]
                db.execute(f"UPDATE work SET {field}=?", (value,))
                db.commit()
                result = self.report()
                self.assertEqual(
                    [x["proveedor"] for x in result["trabajos"]], ["IBM Quantum"]
                )
                self.assertEqual(len(result["excluidos"]), 1)
                self.assertEqual(result["comparaciones"], [])
                db.execute(f"UPDATE work SET {field}=?", (previous,))

    def test_wrong_weekly_deadline_stops_sending_and_comparing(self):
        with closing(sqlite3.connect(self.ibm)) as db, db:
            db.execute("UPDATE strategic_proposals SET expires=expires+1")
        self.assertEqual(pool.proposals(self.base, 30), [])
        result = self.report()
        self.assertEqual(result["trabajos"], [])
        self.assertEqual(len(result["excluidos"]), 2)

    def test_remote_clock_or_duplicate_ibm_identity_invalidates_only_ibm(self):
        with closing(sqlite3.connect(self.ibm)) as db, db:
            db.execute("UPDATE jobs SET provider_finished=?", (pool.stamp(23),))
        result = self.report()
        self.assertEqual(
            [x["proveedor"] for x in result["trabajos"]], ["IQM Resonance"]
        )
        with closing(sqlite3.connect(self.ibm)) as db, db:
            db.execute("UPDATE jobs SET provider_finished=?", (pool.stamp(20),))
            db.execute(
                "INSERT INTO jobs(input_hash,job_id) VALUES('otra-huella','ibm-test')"
            )
        result = self.report()
        self.assertEqual(
            [x["proveedor"] for x in result["trabajos"]], ["IQM Resonance"]
        )
        self.assertEqual(result["comparaciones"], [])
