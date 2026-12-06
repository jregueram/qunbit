import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from learning import team_forward as study
from paper_trading.entry_calibration import COST_EVIDENCE

class ForwardTest(unittest.TestCase):
    def test_only_closed_paired_and_sealed_observations_are_counted(self):
        import json
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)
            with closing(sqlite3.connect(path/"universe-strategy.sqlite3")) as db,db:
                db.execute(study.TABLE)
                db.execute("""CREATE TABLE entry_probes(signal,proposed,due,exit_at,exit,facts,representative,reason)""")
                for sig,when,seal,end,net,opinion,status in [
                        ("a",1000,1001,1902,-25,"WAIT","with_specialist"),
                        ("b",1010,1011,1911,30,"PASS","with_specialist"),
                        ("c",1020,1021,None,None,"PASS","with_specialist"),
                        ("d",1030,1031,1935,40,"PASS","native_only"),
                        ("e",1050,1951,1950,70,"PASS","with_specialist")]:
                    db.execute("INSERT INTO entry_probes VALUES(?,?,?,?,?,?,1,NULL)",
                               (sig,when,when+900,end,json.dumps(dict(reserved_pnl_cents=net,reserved_capital_cents=1000)),
                                json.dumps(dict(cost_evidence=COST_EVIDENCE))))
                    db.execute("INSERT INTO team_forward_entries VALUES(?,?,?,?,?,?,?,?,?,?)",
                               (sig,when,seal,status,"1","buy_edge",opinion,0,"fixture",study.POLICY))
            r=study.report(path,3000)
            self.assertEqual((r["cohort_opportunities"],r["priced"],r["waiting_or_unpriced"],r["native_only"]),(4,3,1,1))
            self.assertEqual((r["baseline_net_chf"],r["committee_net_chf"],r["incremental_chf"]),(.45,.70,.25))
            self.assertEqual((r["kept"],r["avoided_losers"],r["days"]),(2,1,1))
            self.assertEqual(study.report(path,1500)["priced"],0)
