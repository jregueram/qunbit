import hashlib
import json
import sqlite3
import unittest
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from engines.quantum import strategic
from engines.quantum.portable import export_week
from engines.quantum.tournament import probabilities


@unittest.skipUnless(find_spec("qiskit"), "Requiere Qiskit")
class PortableWeeklyCircuit(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.directory = Path(area.name)
        self.dest = self.directory / "piloto.zip"
        self.inputs = {"week_end": 0, "source": "fuente-privada-de-prueba"}
        energies = [0.1, -0.5, 0.3, 0.7, 0.11, 0.3, -0.2, 0.6]
        self.spec = {"energies": energies, "beta": 0.3, "gamma": 0.7,
                     "probabilities": probabilities(energies, 3, 0.7, 0.3)}

    def record(self):
        specs = {strategic.SYMBOL: self.spec}
        key = strategic.fingerprint(self.inputs, specs)
        with closing(sqlite3.connect(self.directory / "qpu-evidence.sqlite3")) as db, db:
            db.execute(strategic.SCHEMA)
            db.execute("INSERT INTO strategic_proposals VALUES(?,?,?,?,?,?,?)",
                       (key, 0, 10, 11, strategic.WEEK, json.dumps(self.inputs), json.dumps(specs)))
        return key

    def test_roundtrip_manifest_and_exclusive_publication(self):
        key = self.record()
        info = export_week(self.directory, self.dest, key)
        with ZipFile(self.dest) as archive:
            self.assertEqual(set(archive.namelist()), {"circuit.qasm", "manifest.json"})
            qasm = archive.read("circuit.qasm")
            self.assertEqual(json.loads(archive.read("manifest.json")), info)
            self.assertNotIn(b"fuente-privada", qasm + archive.read("manifest.json"))
            self.assertEqual(hashlib.sha256(qasm).hexdigest(), info["circuit_sha256"])
            self.assertEqual((info["proposal_sha256"], info["qubits"], info["shots_requested"]), (key, 3, 512))
            self.assertTrue(qasm.startswith(b"OPENQASM 2.0;"))
        original = self.dest.read_bytes()
        with self.assertRaises(FileExistsError):
            export_week(self.directory, self.dest)
        self.assertEqual(self.dest.read_bytes(), original)
        repeat = self.directory / "otra-copia.zip"
        export_week(self.directory, repeat)
        self.assertEqual(repeat.read_bytes(), original)

    def test_mismatched_bit_probabilities_do_not_produce_a_bundle(self):
        self.spec["probabilities"].reverse()
        self.record()
        with self.assertRaisesRegex(ValueError, "distribución"):
            export_week(self.directory, self.dest)
        self.assertFalse(self.dest.exists())
