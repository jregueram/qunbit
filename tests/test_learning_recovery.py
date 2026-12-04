import secrets
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from learning.public_disclosures import DiscoveryWorker, ingest
from learning.public_signals import open_journal
from learning.schema_migrations import migrate
from paper_trading.model_arbiter import COSTS, ForwardLedger
from tests.test_backup import backup

@unittest.skipIf(backup is None, "optional encrypted vault dependency missing")
class LearningRecovery(unittest.TestCase):
    def test_isolated_recovery_preserves_parameters_promoted_decision_and_revisions(self):
        from memory.vault import verify_learning, backup_verified
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            source=root/"hp"
            source.mkdir()
            public=source/"public-learning.sqlite3"
            DiscoveryWorker(public)
            with closing(open_journal(public)) as db:
                db.execute("PRAGMA journal_mode=WAL")
            post=dict(question_id=12,creation_date=2,body="I bought shares in 2016.",
                      content_license="CC BY-SA 4.0",link="https://money.stackexchange.com/questions/12/study")
            self.assertEqual(ingest(public,[post],20),1)
            self.assertEqual(ingest(public,[dict(post,body="I sold shares in 2017.", last_edit_date=21)],22),1)
            model=source/"forward-model-comparison.sqlite3"
            now=[0]
            store=ForwardLedger(model,lambda:now[0])
            blocks=[[2+20*i,12+20*i] for i in range(12)]
            trial=store.register(symbol="test",blocks=blocks,period_seconds=10,expires_at=1000)
            for start,end in blocks:
                now[0]=start+1
                store.freeze(trial,start,start,dict(ridge=dict(predicted_return=.02,latency_ms=1.),hybrid=dict(predicted_return=.01,latency_ms=1.)))
                now[0]=end
                outcomes={m:dict(dict.fromkeys(COSTS,0.),gross_return=v,fill_ratio=1.) for m,v in (("ridge",.002),("hybrid",.01))}
                store.settle(trial,start,.02,outcomes)
            before=store.decision("test",now[0])
            self.assertEqual(before["winner"],"hybrid")
            archive=root/"study.vault"
            password=secrets.token_urlsafe(32)
            recorded=backup_verified(source,archive,password)
            from backend.learning_evidence import report as dashboard_report
            import time
            self.assertEqual(dashboard_report(source,time.time())["recovery"]["archive_sha256"],recorded["archive_sha256"])
            destination=root/"restored"
            report=verify_learning(archive,destination,password)
            public_report=report["databases"][public.name]
            self.assertEqual(public_report["tables"]["external_disclosures"],2)
            self.assertEqual(public_report["component_versions"]["public-signals"],2)
            self.assertEqual(report["databases"][model.name]["tables"]["outcomes"],12)
            self.assertEqual(ForwardLedger(destination/model.name).decision("test",now[0]),before)
            for name in (model.name,public.name):
                with closing(sqlite3.connect(source/name)) as original, closing(sqlite3.connect(destination/name)) as restored:
                    self.assertEqual(list(original.iterdump()), list(restored.iterdump()))
            with self.assertRaises(FileExistsError):
                verify_learning(archive,destination,password)

    def test_versioned_migration_failure_leaves_previous_state(self):
        with closing(sqlite3.connect(":memory:")) as db:
            first="CREATE TABLE IF NOT EXISTS samples(id INTEGER PRIMARY KEY);"
            migrate(db,"signals",(first,))
            with self.assertRaises(sqlite3.Error):
                migrate(db,"signals",(first,"CREATE TABLE experiment(id); INSERT INTO missing VALUES(1);"))
            self.assertEqual(db.execute("SELECT version FROM learning_migrations").fetchone()[0],1)
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='experiment'").fetchone())
            migrate(db,"signals",(first,"CREATE TABLE experiment(id);"))
            with self.assertRaises(ValueError):
                migrate(db,"signals",(first,))
