import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock
from learning.qwen_rules import record_decision
from learning.qwen_proposal_review import step


class ProposalReviewTests(unittest.TestCase):
    def test_accounting_clock_and_identity(self):
        for finish,status in [(110,"timely"),(121,"late")]:
            with self.subTest(finish=finish), tempfile.TemporaryDirectory() as temp:
                root=Path(temp)
                facts=dict(at=99,action="pass",physical=[dict(provider="IQM",expires=120)],
                           evidence=dict(route="core",book=dict(ask_at=98,bid_at=98),fee_chf_cents=10))
                record_decision(root,"p",facts)
                record_decision(root,"p",facts)
                infer=Mock(return_value="WAIT")
                self.assertTrue(step(root,infer,iter([100,finish]).__next__))
                self.assertFalse(step(root,infer,lambda:150))
                infer.assert_called_once_with(facts)
                with closing(sqlite3.connect(root/"qwen-final.sqlite3")) as db:
                    self.assertEqual(db.execute("SELECT state,opinion,expires FROM model_reviews").fetchone(),(status,"WAIT",120))
                    self.assertEqual(db.execute("SELECT json_extract(body,'$.action') FROM decisions").fetchone(),("pass",))

    def test_expired_book_never_calls_model(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            record_decision(root,"e",dict(at=99,action="pass",evidence=dict(route="extended",book=dict(bid_at=92,ask_at=94))))
            infer=Mock()
            self.assertTrue(step(root,infer,lambda:153))
            infer.assert_not_called()
