import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from learning.public_disclosures import DiscoveryWorker, ingest


class Disclosures(unittest.TestCase):
    def test_revision_is_not_a_second_trade(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"source.sqlite3"
            post = dict(question_id=1, creation_date=5,content_license="CC BY-SA 4.0",
                        link="https://money.stackexchange.com/questions/1/test",
                        body="I bought shares yesterday.")
            self.assertEqual(ingest(path,[post,post],10),1)
            post.update(body="If I bought shares yesterday, would that count?",last_edit_date=12)
            self.assertEqual(ingest(path,[post],11),0)
            self.assertEqual(ingest(path,[post],13),1)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("select classification from external_disclosures order by first_seen").fetchall(),
                                 [("retrospective_declaration",),("insufficient_evidence",)])

    def test_restart_respects_provider_delay(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"source.sqlite3"
            with patch("learning.public_disclosures.fetch", return_value={"items":[],"quota_remaining":99,"backoff":36000}) as api:
                self.assertEqual(DiscoveryWorker(path).poll(),36000)
                self.assertGreater(DiscoveryWorker(path).poll(),35990)
                api.assert_called_once()
