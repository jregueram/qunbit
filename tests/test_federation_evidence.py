import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch
from backend import mobile_capacity,volunteer_compute
from backend.identity import Denied
from engines.quantum import expansion_dispatch
from learning import expansion_study as study

class FederationEvidence(unittest.TestCase):
    def test_late_input_cannot_change_closed_vote(self):
        with tempfile.TemporaryDirectory() as tmp:
            d=Path(tmp); source=d/"qwen-final.sqlite3"
            order=sqlite3.connect(source)
            order.execute("CREATE TABLE decision_history(id TEXT,at REAL,body TEXT)")
            order.execute("INSERT INTO decision_history VALUES('paper-order',10,?)",(json.dumps(dict(market="ETH",action="pass",side="buy")),))
            order.commit();order.close()
            before=source.read_bytes()
            with closing(expansion_dispatch.connect(d)) as db,db:
                db.executescript(study.ARCHIVE);study.archive(d,db,150)
                db.execute("INSERT INTO research_inputs VALUES(?,?,?,?,?,?,?,?,?)",("experiment","ETH",130,100,"machine","job",.8,1,"validated"))
            with sqlite3.connect(":memory:") as offers:
                study.freeze(offers,d,"past","ETH",90,95,"PASS")
                study.freeze(offers,d,"future","ETH",140,145,"PASS")
                study.freeze(offers,d,"past","ETH",140,145,"WAIT")
                self.assertEqual(offers.execute("SELECT baseline,challenger,received FROM physical_shadow_plans ORDER BY sealed").fetchall(),
                                 [("PASS","PASS",None),("PASS","WAIT",130.)])
            self.assertEqual(before,source.read_bytes())

    def test_telemetry_legacy_and_capacity_ceiling(self):
        base={k:v for k,v in mobile_capacity.basic().items() if k in mobile_capacity.FIELDS}
        self.assertEqual(mobile_capacity.normalize(base)["context_tokens"],0)
        with self.assertRaises(Denied):
            mobile_capacity.normalize(dict(base,telemetry={"free_ram_mib":-1}))
        metrics={"free_ram_mib":720,"concurrency":1}
        self.assertEqual(mobile_capacity.normalize(dict(base,telemetry=metrics))["telemetry"],metrics)

    def test_volunteer_limits_survive_older_claims_and_revocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            d=Path(tmp); key="3e"*32
            volunteer_compute.enroll(d,dict(credential=key,family="web",cores="1-2",consent=True))
            with patch("backend.volunteer_compute.candles.claim_public",return_value={"id":"ab"*16}) as claim:
                limits=dict(hourly=1,model=False)
                self.assertIsNotNone(volunteer_compute.perform(d,"claim",dict(credential=key,limits=limits))["job"])
                self.assertIsNone(volunteer_compute.perform(d,"claim",dict(credential=key))["job"])
                self.assertEqual(claim.call_count,1)
                self.assertEqual(claim.call_args.args[-1]["input_token_budget"],0)
            volunteer_compute.perform(d,"revoke",dict(credential=key))
            with self.assertRaises(Denied):volunteer_compute.perform(d,"claim",dict(credential=key))
