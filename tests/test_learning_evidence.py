import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from backend.learning_evidence import report
from learning import external_challenger as ext


class LearningEvidenceTests(unittest.TestCase):
    def test_partial_journal_preserves_absence(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)
            with closing(sqlite3.connect(path / "public-learning.sqlite3")) as db:
                db.execute("CREATE TABLE external_disclosures(source_id INTEGER)")
            data=report(path,1000)
            self.assertEqual(data["discovery_status"],"readable")
            self.assertIsNone(data["verification"])
            self.assertIsNone(data["training"])

    def test_training_reflects_committed_timestamp_only(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)
            ext.ingest(path/"forward-model-comparison.sqlite3",dict(source="audited-test",
                sample_id="1",symbol="BTC",period_seconds=60,group_id="1",available_at=100,
                matured_at=160,features={"prior_return":.01},label=.015),now=170)
            self.assertEqual(report(path,169)["training"],[])
            self.assertEqual(report(path,170)["training"],[dict(source="audited-test",samples=1,latest=170.0)])

    def test_public_signals_separate_from_retrospective_posts(self):
        from learning.public_signals import accept, open_journal
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)
            journal=path/"public-learning.sqlite3"
            post=dict(id="signal-1",symbol="kraken:BTCUSD",side="buy",start=180,period_seconds=60,published=110)
            self.assertEqual(accept(journal,"source/test",post,120),"pending")
            self.assertEqual(accept(journal,"source/test",dict(post,side="sell"),130),"quarantined")
            with closing(open_journal(journal)) as db,db:
                db.execute("INSERT INTO public_journal_status VALUES(?,?,?,?)",("source/test",135,"blocked","ValueError"))
                db.execute("CREATE TABLE external_disclosures(classification TEXT, first_seen REAL)")
                db.execute("INSERT INTO external_disclosures VALUES('retrospective_declaration',100)")
            r=report(path,140)
            self.assertEqual(r["public_stages"],[dict(stage="quarantined",samples=1)])
            self.assertEqual(r["public_signals"][0]["reason"],"edited")
            self.assertEqual(r["public_edits"][0]["revisions"],1)
            self.assertEqual(r["public_journals"][0]["status"],"blocked")
            self.assertEqual(r["verification"],[dict(classification="retrospective_declaration",samples=1)])
            self.assertFalse(r["training"])
