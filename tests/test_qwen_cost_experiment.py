from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from learning.qwen_cost_experiment import DAY, evaluate, operation_memory


class CostStudy(unittest.TestCase):
    def test_strictly_prior_completed_day_and_costs(self):
        rows=[(10,20,"gate:A",100,110,1,8),(20,DAY+8,"gate:B",100,10,1,-92),
              (DAY+10,DAY+20,"gate:A",100,95,2,-9),(DAY+20,DAY+30,"gate:C",100,135,6,23),
              (DAY+23,3*DAY,"gate:D",100,100,1,-2)]
        result=evaluate(rows,2*DAY)
        fold=result["days"][1]
        self.assertEqual((fold["observations"],fold["skipped"],fold["skipped_winners"]),(2,1,1))
        self.assertEqual((fold["candidate_cents"],fold["reference_cents"]),(-9,14))
        self.assertEqual(result["complete_test_days"],1)
        self.assertEqual(result["candidate_drawdown_cents"],9)

    def test_memory_excludes_other_markets_and_future_or_simultaneous_fills(self):
        with tempfile.TemporaryDirectory() as t:
            d=Path(t)
            with closing(sqlite3.connect(d/"paper_v2.sqlite3")) as db,db:
                db.execute("CREATE TABLE market_fills(market_key,at,side,gross,fee)")
                for m,at in [("gate:A",99),("gate:A",100),("gate:A",101),("mexc:A",98)]:
                    db.execute("INSERT INTO market_fills VALUES(?,?,'buy',124,5)",(m,at))
            with closing(sqlite3.connect(d/"autonomous-optimizer.sqlite3")) as db,db:
                db.execute("CREATE TABLE finance_episodes(instrument,closed_at,net_pnl_chf)")
                db.executemany("INSERT INTO finance_episodes VALUES('gate:A',?,?)",[(97,-.21),(101,1)])
            memory=operation_memory(d,dict(market="gate:A",at=100,evidence=dict(route="extended")))
            self.assertEqual([r["at"] for r in memory["previous_paper_fills"]],[99])
            self.assertEqual(memory["previous_closed_episodes"],[{"closed_at":97,"net_pnl_chf":-.21}])
