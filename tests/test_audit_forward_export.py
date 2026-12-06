import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import closing

from scripts.audit_forward_export import SOURCE, _SCHEMA, export


class AuditReferenceExport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src, self.dst = (Path(tmp.name)/n for n in ("src", "dst"))
        self.raw = b"CURRENCY,CURRENCY_DENOM,FREQ,TIME_PERIOD,OBS_VALUE\nCHF,EUR,D,2026-12-02,0.9223\n"
        with closing(sqlite3.connect(self.src)) as db:
            db.executescript(_SCHEMA)
            db.execute("INSERT INTO captures VALUES(1,?,?,?,?,?,?)",
                       ("2026-12-02","2026-12-02T18:00:00+00:00","0.9223",SOURCE,
                        hashlib.sha256(self.raw).hexdigest(),self.raw))
            db.execute("INSERT INTO forecasts VALUES('2026-12-02','2026-12-03','2026-12-02T18:00:00+00:00',1,0.5,0,'pending',NULL,NULL,NULL)")
            db.commit()

    def test_roundtrip(self):
        export(self.src,self.dst,lambda _:self.raw)
        with closing(sqlite3.connect(self.dst)) as db:
            self.assertEqual([(self.raw,)],db.execute("select csv from captures join forecasts on source_id=id").fetchall())
        with self.assertRaises(FileExistsError):
            export(self.src,self.dst,lambda _:self.raw)

    def test_unverified_public_capture(self):
        with self.assertRaises(ValueError):
            export(self.src,self.dst,lambda _:b"changed")
        self.assertFalse(self.dst.exists())

    def test_orphan(self):
        with closing(sqlite3.connect(self.src)) as db:
            db.execute("DELETE FROM captures")
            db.commit()
        with self.assertRaisesRegex(ValueError,"foreign key"):
            export(self.src,self.dst,lambda _:self.raw)
        self.assertFalse(self.dst.exists())
