"""A restarted worker may expire an orphan, never replay or replace a current order."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from backend.qwen_history import pretrade_detail
from backend.qwen_panel import decision_revision
from backend.qwen_peer import schema
from learning.qwen_proposal_review import close_expired_pretrades
from learning.qwen_rules import record_decision


class PretradeRecovery(unittest.TestCase):
    def test_expiry_restart_boundary_latest_version_and_idempotence(self):
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            def propose(key, at, deadline, autonomous=False):
                required = {"digest": key, "owner": "owner", "devices": ["phone"]}
                if autonomous:
                    required["compute_policy"] = "hp-autonomous-v2"
                row = dict(at=at, market=key, action="pending", pretrade_required=required,
                           evidence={"expires": deadline})
                record_decision(directory, key, row)
                return row
            orphan = propose("orphan", 90, 100)
            active = propose("active", 95, 150, True)
            propose("started_in_this_run", 110, 120)
            final = propose("already_final", 90, 100)
            final.update(action="wait")
            record_decision(directory, "already_final", final)
            with closing(sqlite3.connect(directory / "qwen-final.sqlite3")) as db, db:
                seq = db.execute("SELECT rowid FROM decision_history WHERE id='orphan'").fetchone()[0]
                schema(db)
                db.execute("""CREATE TABLE model_reviews(seq INTEGER PRIMARY KEY,started REAL,
                    finished REAL,expires REAL,state TEXT,opinion TEXT,policy TEXT)""")
                db.execute("INSERT INTO model_reviews VALUES(?,92,96,100,'timely','PASS','pretrade-independent-v1')", (seq,))
                db.execute("INSERT INTO peer_leases VALUES(?, 'owner','phone','key',100,'WAIT',98)", (seq,))
            revision = decision_revision(directory)
            self.assertIn("dispositivos", pretrade_detail(orphan))
            self.assertIn("pueden aportar", pretrade_detail(active))
            self.assertEqual(close_expired_pretrades(directory, 130, 110), (1, 150))
            self.assertGreater(decision_revision(directory), revision)
            self.assertEqual(close_expired_pretrades(directory, 150, 110), (1, None))
            self.assertEqual(close_expired_pretrades(directory, 160, 110), (0, None))
            with closing(sqlite3.connect(directory / "qwen-final.sqlite3")) as db:
                rows = {k:json.loads(v) for k,v in db.execute("SELECT id,body FROM decisions")}
                history = list(db.execute("SELECT body FROM decision_history WHERE id='orphan' ORDER BY rowid"))
            self.assertEqual(len(history), 2)
            self.assertEqual(json.loads(history[0][0]), orphan)
            self.assertEqual(rows["already_final"], final)
            self.assertEqual(rows["started_in_this_run"]["action"], "pending")
            evidence = rows["orphan"]["pretrade_consensus"]
            self.assertEqual(evidence["hp_vote"], "PASS")
            self.assertEqual((evidence["hp_vote_started"], evidence["hp_vote_finished"]), (92, 96))
            self.assertEqual(evidence["votes"], [dict(device="phone", opinion="WAIT", received=98)])
            self.assertNotIn("hp_vote", rows["active"]["pretrade_consensus"])
            for key in ("orphan", "active"):
                self.assertEqual(rows[key]["action"], "wait")
                proof = rows[key]["pretrade_consensus"]
                self.assertEqual(proof["status"], "expired")
                self.assertIsNone(proof["hp_opinion"])
                self.assertNotIn("pretrade_required", rows[key])
