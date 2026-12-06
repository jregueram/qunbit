import json
from pathlib import Path
import tempfile
import unittest

from paper_trading.v2_engine import Engine


class PaperCampaignGenesis(unittest.TestCase):
    def test_seed_and_restart_preserve_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            config=root/"paper-campaign-seed.json"
            config.write_text(json.dumps({"initial_chf_cents":10000,"previous_cycle":123}),encoding="utf-8")
            e=Engine(root,registry=object(),feed=object())
            e._verify()
            config.write_text(json.dumps({"initial_chf_cents":1}),encoding="utf-8")
            e=Engine(root,registry=object(),feed=object())
            with e._conn() as db:
                self.assertEqual([(10000,10000)],list(map(tuple,db.execute("select units,value_cents from funding"))))
                self.assertEqual((10000,10000),tuple(db.execute("select peak,day_open from portfolio").fetchone()))
                self.assertEqual(123,db.execute("select previous_cycle from paper_campaign").fetchone()[0])
