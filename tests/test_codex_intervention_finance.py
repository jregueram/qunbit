import json
import sqlite3
import unittest

from scripts.codex_intervention import equity_change, evidence_digest


class EquityChange(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE cycles(id INTEGER PRIMARY KEY, started REAL, report TEXT)")

    def record(self, started, as_of, equity):
        report = {"financial": {"as_of": as_of, "equity_chf": equity}}
        self.db.execute("INSERT INTO cycles(started,report) VALUES(?,?)", (started, json.dumps(report)))

    def test_selects_nearest_valuation_for_each_window(self):
        self.record(100000, 98200, 9900)
        self.record(98200, 98130, 9800)
        self.record(13600, 13600, 10000)
        current = {"as_of": 100000, "equity_chf": 9850}
        self.assertEqual(equity_change(self.db, current, 1800), -50)
        self.assertEqual(equity_change(self.db, current, 86400), -150)

    def test_repeated_or_partial_valuations_leave_window_empty(self):
        self.record(98200, 100000, 9850)
        self.record(98201, 98200, None)
        current = {"as_of": 100000, "equity_chf": 9850}
        self.assertIsNone(equity_change(self.db, current, 1800))
        self.record(98202, 98200, 9800)
        self.assertIsNone(equity_change(self.db, dict(current, equity_chf=None), 1800))


    def test_fresh_campaign_never_uses_an_older_wallet(self):
        self.record(1000, 1000, 9820)
        current = {"as_of": 2800, "equity_chf": 10000, "campaign_started": 1050}
        self.assertIsNone(equity_change(self.db, current, 1800))
        current["as_of"] = 2860
        self.assertIsNone(equity_change(self.db, current, 1800))
        self.record(1051, 1051, 10000)
        self.assertEqual(equity_change(self.db, current, 1800), 0)

class EvidenceDigest(unittest.TestCase):
    def test_only_mature_evidence_triggers_review_with_same_cursor_and_jobs(self):
        prospective = {"mature": 1, "pending": 0}
        experiments = {"outcomes": 9, "predictions": 12, "routes": []}
        current = {
            "quantum": {"pending_jobs": {}, "physical_learning": {"prospective": prospective}},
            "experiments": experiments,
        }
        original = evidence_digest(290, current, None, [])
        prospective["pending"] = 1
        experiments["predictions"] = 13
        self.assertEqual(evidence_digest(290, current, None, []), original)
        prospective["mature"] = 2
        physical_update = evidence_digest(290, current, None, [])
        self.assertNotEqual(physical_update, original)
        experiments["outcomes"] = 10
        self.assertNotEqual(evidence_digest(290, current, None, []), physical_update)

    def test_components_explain_maturation_and_keep_private_task_text_out(self):
        from scripts.codex_intervention import review_trigger
        parts = {"economic_outcomes": 9, "pending_tasks": ["private task"]}
        signatures, initial = review_trigger(parts, {})
        self.assertIsNone(initial)
        self.assertNotIn("private task", json.dumps(signatures))
        previous = {"evidence_signatures": signatures}
        self.assertEqual(review_trigger(parts, previous)[1], [])
        self.assertEqual(review_trigger(dict(parts, economic_outcomes=10), previous)[1],
                         ["economic_outcomes"])
