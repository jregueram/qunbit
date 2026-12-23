"""Attribution of measured time to the HP and optional Android reviewers."""

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from backend import qwen_peer


class AutonomousComputeShare(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.db = sqlite3.connect(self.directory / "qwen-final.sqlite3")
        self.addCleanup(self.db.close)
        with self.db:
            self.db.execute("CREATE TABLE decision_history(body TEXT)")
            self.db.execute("""CREATE TABLE model_reviews(
                seq INTEGER PRIMARY KEY, started REAL, finished REAL, expires REAL,
                state TEXT, opinion TEXT, policy TEXT NOT NULL)""")

    def ballot(self, seq, started, finished, *, autonomous=True, state="timely", owner="account"):
        required = {"owner": owner}
        if autonomous:
            required["compute_policy"] = "hp-autonomous-v2"
        with self.db:
            self.db.execute("INSERT INTO decision_history(rowid,body) VALUES(?,?)",
                            (seq, json.dumps({"pretrade_required": required})))
            self.db.execute("INSERT INTO model_reviews VALUES(?,?,?,200,?,'PASS','pretrade-independent-v1')",
                            (seq,started,finished,state))

    def report(self, now=110):
        return qwen_peer.compute_share(self.directory, "account", now)

    def test_solo_ballot_remains_visible_after_the_measurement_window(self):
        self.ballot(1, 100, 102)
        self.ballot(2, 105, None, state="running")
        self.ballot(3, 105, 106, state="failed")
        report = self.report()
        hp, = report["devices"]
        self.assertEqual((report["measured_ms"], hp["ms"], hp["last_ms"], hp["last_pct"]),
                         (2000, 2000, 2000, 100.0))
        self.assertEqual(hp["last_seq"], 1)
        self.assertNotIn("last_arbitration_ms", hp)
        self.assertEqual(self.report(500)["measured_ms"], 0)
        self.assertEqual(self.report(500)["devices"][0]["last_ms"], 2000)
        self.ballot(4, 106, 108, owner="another-account")
        self.assertEqual(self.report()["devices"][0]["last_seq"], 1)
        self.assertEqual(self.report()["measured_ms"], 2000)

    def test_existing_arbitration_and_new_optional_peer_each_count_once(self):
        self.ballot(1, 95, 97, autonomous=False)
        with self.db:
            qwen_peer.schema(self.db)
            self.db.execute("INSERT INTO peer_consensus VALUES(1,98,200,'timely','[]','PASS',101)")
            self.db.execute("INSERT INTO peer_timings VALUES(1,'account','phone',92,96,1000)")
            self.db.execute("INSERT INTO peer_leases VALUES(1,'account','phone','fixture',200,'PASS',96)")
        qwen_peer.note_ready(self.directory, "account", "phone", "Android", 95)
        report = self.report()
        hp, phone = report["devices"]
        self.assertEqual((hp["last_ballot_ms"], hp["last_arbitration_ms"], hp["last_ms"]), (2000, 3000, 5000))
        self.assertEqual((phone["ms"], report["measured_ms"]), (1000, 6000))
        self.ballot(2, 105, 107)
        with self.db:
            self.db.execute("INSERT INTO peer_timings VALUES(2,'account','phone',105,107,1000)")
            self.db.execute("INSERT INTO peer_leases VALUES(2,'account','phone','fixture',200,'WAIT',107)")
        report = self.report()
        hp, phone = report["devices"]
        self.assertEqual((hp["last_ms"], hp["last_pct"], phone["last_pct"]), (2000, 66.7, 33.3))
        self.assertEqual((hp["ms"], phone["ms"], report["measured_ms"]), (7000, 2000, 9000))
