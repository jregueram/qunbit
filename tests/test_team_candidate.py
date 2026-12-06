import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from agents.opportunity_routing import MAX_AGE, hash_value
from agents.role_checks import SPECS
from learning import team_candidate as candidate
from learning import team_postseal
from paper_trading.entry_calibration import COST_EVIDENCE


class BTCFeeRegime(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE entry_probes(signal TEXT PRIMARY KEY,entry TEXT,facts TEXT)")
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))

    def params(self,quote="USDT",fee=5):
        self.db.execute("INSERT OR REPLACE INTO entry_probes VALUES(?,?,?)",
                        ("s",json.dumps(dict(quote=quote)),json.dumps(dict(entry_gross_cents=1000,
                         reserved_entry_fee_cents=fee,cost_evidence=COST_EVIDENCE))))

    def test_exact_fee_boundary_receipt_and_matched_mechanical_ablation(self):
        self.params()
        native=dict(fingerprint="abc",btc_signal="sell",data_at=999)
        obs=dict(fingerprint="abc",role=1,model="test",cycle="c",summary=SPECS[1][3][1])
        with patch.object(candidate,"_observations",return_value=[obs]) as fetch, patch.object(candidate,"source_signal",return_value=native):
            plan=candidate.freeze_plan(self.db,self.root,"s","gate:AAA_USDT",1000)
        self.assertEqual(fetch.call_args.args[1]["market"],"BTC/CHF")
        self.assertEqual((plan["model"],plan["mechanical"],plan["fee_only"],plan["same_source"]),("WAIT","WAIT","WAIT",True))
        state=candidate.empty()
        candidate.count(state,dict(plan,sealed=1001))
        candidate.price(state,plan,-80)
        self.assertEqual((state["incremental_vs_native_chf"],state["same_source_incremental_chf"],
                          state["compute_break_even_vs_mechanical_chf"]),(0.8,0,0))
        self.assertIs(state["positive_compute_cost_can_leave_gain"],False)

    def test_noneligible_does_not_request_evidence_and_unavailable_model_falls_back(self):
        for quote,fee in (("USDT",4),("CHF",6)):
            self.params(quote,fee)
            with patch.object(candidate,"_observations",side_effect=AssertionError("unused")):
                p=candidate.freeze_plan(self.db,self.root,"s","gate:AAA",1000)
                self.assertEqual((p["high_fee"],p["model"],p["mechanical"],p["fee_only"]),(False,"PASS","PASS","PASS"))
        self.params()
        with patch.object(candidate,"_observations",return_value=[]), patch.object(candidate,"source_signal",return_value=dict(btc_signal="sell",fingerprint="x")):
            p=candidate.freeze_plan(self.db,self.root,"s","gate:AAA_USDT",1000)
        self.assertEqual((p["model"],p["mechanical"],p["fee_only"],p["same_source"]),("PASS","WAIT","WAIT",False))

    def test_reject_future_or_expired_native_data_and_do_not_enroll_historical_rows(self):
        for at in (1001,999-MAX_AGE):
            raw=json.dumps(dict(status="funcional",data_at=at,metrics=dict(signals=dict(BTC="sell"))))
            self.assertIsNone(candidate.decode_source(raw,1000))
        self.db.execute("CREATE TABLE team_forward_entries(signal PRIMARY KEY,proposed,sealed)")
        self.db.execute("INSERT INTO team_forward_entries VALUES('old',900,901)")
        with patch("time.time",return_value=950):
            team_postseal.install(self.db)
        self.assertEqual(candidate.load(self.db,0,2000),{})
        self.params()
        p=candidate.freeze_plan(self.db,self.root,"s","gate:TEST_USDT",1000)
        self.db.execute("INSERT INTO team_forward_entries VALUES('s',1000,1001)")
        candidate.save(self.db,"s",1001,p)
        candidate.save(self.db,"s",1001,dict(p,model="WAIT"))
        self.assertEqual(candidate.load(self.db,0,1000),{})
        self.assertEqual(candidate.load(self.db,0,1001)["s"]["model"],"PASS")
        self.db.execute("UPDATE team_forward_candidates SET digest='bad'")
        self.assertEqual(candidate.load(self.db,0,1001),{})
        with closing(sqlite3.connect(self.root/"legacy.sqlite")) as db:
            db.execute("CREATE TABLE unrelated(x)")
        self.assertIsNone(team_postseal.claim(self.root/"legacy.sqlite",1001))
