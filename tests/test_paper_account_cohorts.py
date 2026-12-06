import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from backend.owner_performance import FILE, PrivatePerformance
from paper_trading.v2_engine import Engine
from scripts.morning_paper import Monitor, NAME, ledger_owner, ro
from tests.test_v2_engine import Advisor, Frames


class AccountCohorts(unittest.TestCase):
    def test_reset_preserves_prior_journal_reports_and_resumes_current_cut(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            feed = Frames()
            engine = Engine(root, Advisor(), feed=feed, clock=lambda: feed.now)
            engine.step()
            old = Monitor(root, root, clock=lambda: feed.now)
            old.capture(start=True)
            old.render()
            paths = (old.path, old.private / FILE, old.private / NAME, root / NAME)
            hashes = {p: hashlib.sha256(p.read_bytes()).digest() for p in paths}

            with engine._conn(True) as db:
                db.execute("UPDATE funding SET at='new-account' WHERE id='genesis'")
            fresh = Monitor(root, root, clock=lambda: feed.now)
            with closing(ro(engine.db)) as db:
                owner = ledger_owner(db)
            self.assertEqual(fresh.private, old.private / "cohorts" / owner[:16])
            with self.assertRaises(ValueError):
                fresh.capture()
            with self.assertRaises(ValueError):
                old.render("outdated watcher")
            with self.assertRaises(ValueError):
                old.revision("obsolete")
            fresh.capture(start=True)
            fresh.render()
            reader = PrivatePerformance(root, lambda: feed.now)
            self.assertEqual(reader.get()["status"], "available")
            self.assertEqual((old.private / "active-cohort.txt").read_text(),owner[:16])
            self.assertTrue((fresh.private / FILE).is_file())
            resumed = Monitor(root, root, clock=lambda: feed.now)
            self.assertEqual(resumed.path, fresh.path)
            self.assertEqual(resumed.capture(), feed.now)
            for p, digest in hashes.items():
                self.assertEqual(hashlib.sha256(p.read_bytes()).digest(), digest)
            # An occupied short-prefix path must also match its full, immutable anchor.
            with closing(sqlite3.connect(fresh.path)) as db, db:
                db.execute("DROP TRIGGER anchor_immutable")
                raw = json.loads(db.execute("SELECT payload FROM anchor WHERE id=1").fetchone()[0])
                raw["owner"] = owner[:16] + "different"
                db.execute("UPDATE anchor SET payload=?", (json.dumps(raw),))
            with self.assertRaises(ValueError):
                Monitor(root, root, clock=lambda: feed.now)
