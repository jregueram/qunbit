import json
from contextlib import closing
from pathlib import Path
import tempfile
import sqlite3
import unittest

from learning.optimizer_finance import audit,closed_episodes,risk_metrics


class FinanceAudit(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name)
        self.db=sqlite3.connect(self.root/"research.sqlite")
        self.addCleanup(self.db.close)
        self.path=self.root/"operaciones_qunbit.json"
        self.funding=[dict(asset="CHF",quantity="1000",value_chf=1000,at=0)]
        self.rows=[
            dict(id="1",asset="BTC",market_key="kraken:XBTCHF",execution="paper",side="buy",quantity="2",at=2,gross_chf=100,fee_chf=1),
            dict(id="2",asset="BTC",market_key="kraken:XBTCHF",execution="paper",side="sell",quantity="1",at=3,gross_chf=70,fee_chf=1)]
        with closing(sqlite3.connect(self.root/"paper_v2.sqlite3")) as db,db:
            db.execute("CREATE TABLE cycles(id INTEGER PRIMARY KEY,at REAL,books TEXT,equity INTEGER)")
            db.execute("INSERT INTO cycles VALUES(1,4,?,103800)",(json.dumps({"BTC":{"bid":69,"ask":71,"bid_at":4,"ask_at":4}}),))
        self.save()

    def save(self):
        self.path.write_text(json.dumps(dict(mode="paper",currency="CHF",schema_version=1,operations=self.rows,
            totals={"operations":len(self.rows)},capital_movements=self.funding)),encoding="utf8")

    def read(self):
        return audit(self.db,self.root,self.root)

    def test_partial_sale_realized_unrealized_fees_and_mature_closed_episode(self):
        first=self.read()
        self.assertEqual(first["realized_pnl_chf"],18.5)
        self.assertEqual(first["unrealized_pnl_chf"],19.5)
        self.assertEqual(first["net_pnl_chf"],38.)
        self.assertEqual(first["fees_chf"],2.)
        self.assertEqual(first["reconciliation"]["difference_chf"],0.)
        self.assertEqual(list(closed_episodes(self.db)),[])
        self.rows.append(dict(self.rows[1],id="3",at=5))
        self.save()
        self.assertEqual(self.read()["ingest"]["added"],1)
        episode,=closed_episodes(self.db)
        self.assertEqual((episode["opened_at"],episode["closed_at"],episode["cost_basis_chf"],episode["net_pnl_chf"]),(2.,5.,101.,37.))
        with closing(sqlite3.connect(self.root/"research.sqlite")) as reopened:
            self.assertTrue(audit(reopened,self.root,self.root)["ingest"]["unchanged_file"])
            self.assertEqual(list(closed_episodes(reopened)),[episode])

    def test_edits_removals_and_invalid_snapshot_transactionally_rolled_back(self):
        self.read()
        self.rows[1]["fee_chf"]=2;self.save()
        r=self.read()
        self.assertEqual((r["ingest"]["modified"],r["realized_pnl_chf"]),(1,17.5))
        self.rows.append(dict(self.rows[1]))
        self.save()
        self.assertEqual(self.read()["status"],"unavailable")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM finance_receipts").fetchone()[0],2)
        self.rows=self.rows[:1];self.save()
        self.assertEqual(self.read()["ingest"]["removed"],1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM finance_changes").fetchone()[0],4)

    def test_unknown_mark_and_funding_are_not_profit(self):
        self.rows[0].update(asset="XYZ",market_key="gate:XYZ",order_id="1")
        self.rows=self.rows[:1]
        self.funding.append(dict(asset="CHF",quantity=100,value_chf=100,at=1))
        self.save()
        r=self.read()
        self.assertIsNone(r["net_pnl_chf"])
        self.assertIsNone(r["unrealized_pnl_chf"])
        self.assertEqual(r["capital_contributed_chf"],1100.)
        self.assertEqual(r["status"],"partial")
        history=[(86400*i-1,10000 if i<10 else 20000) for i in range(1,35)]
        metrics=risk_metrics(history,[(86400*9,100)])
        self.assertEqual(metrics["drawdown_pct"],0)
        self.assertIsNone(metrics["sharpe"])
        self.assertEqual(metrics["daily_returns_count"],33)
        history[-1]=(history[-1][0],18000)
        metrics=risk_metrics(history,[(86400*9,100)])
        self.assertAlmostEqual(metrics["drawdown_pct"],10)
        self.assertIsNotNone(metrics["sortino"])

    def test_metadata_refresh_preserves_closed_episode_rows(self):
        self.rows.append(dict(self.rows[1], id="3", at=5))
        self.save()
        self.assertEqual(self.read()["closed_episodes"], 1)
        self.db.execute("""CREATE TEMP TRIGGER observe_rebuild BEFORE DELETE ON finance_episodes
                           BEGIN SELECT RAISE(FAIL, 'unexpected episode rebuild'); END""")
        export = json.loads(self.path.read_bytes())
        export["generated_at"] = "2026-12-04T04:30:01Z"
        self.path.write_text(json.dumps(export), encoding="utf8")
        refreshed = self.read()
        self.assertEqual(refreshed["status"], "measured", refreshed["diagnostics"])
        self.assertEqual(refreshed["closed_episodes"], 1)
