from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock
import json
import sqlite3

from engines.quantum import market_pool as pool
from engines.quantum.ibm_provider import ReserveProtected


class MarketResearchTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = 1800000030
        self.close = self.now // 300 * 300
        self.policy = self.root / "quantum-policy.json"
        self.policy.write_text('{"ibm_open":true}')
        self.source = self.root / "universe-strategy.sqlite3"
        with closing(sqlite3.connect(self.source)) as db, db:
            db.executescript("CREATE TABLE bars(market,close_at,close_price,known,PRIMARY KEY(market,close_at));"
                             "CREATE TABLE entry_probes(market,due);")
            for name in ("gate:A_USDT", "gate:B_USDT", "gate:C_USDT"):
                db.executemany("INSERT INTO bars VALUES(?,?,?,?)",[
                    (name,self.close-i*300,100-i,self.close-i*300+1) for i in range(6)])
            db.executemany("INSERT INTO bars VALUES(?,?,?,?)",[
                ("gate:FUTURE",self.close-i*300,90+i,self.now+1) for i in range(6)] +
                [("gate:STALE",self.close-1800-i*300,103,self.close-1700-i*300) for i in range(6)])
        self.provider=Mock()
        self.provider.connection_probe.return_value=350
        self.provider.submit.return_value=("research-job","ibm_backend")
        self.factory=Mock(return_value=self.provider)

    def cycle(self):
        return pool.cycle(self.root,clock=lambda:self.now,factory=self.factory)

    def test_offline_status_does_not_create_files(self):
        result=pool.market_pool_status(self.root,self.now)
        self.assertEqual(result["state"],"awaiting_screen")
        self.assertFalse((self.root/pool.FOLDER).exists())
        self.assertFalse(result["order_authority"])

    def test_batch_deduplication_and_classical_comparison(self):
        self.assertEqual(self.cycle(),"submitted")
        board=pool.market_pool_status(self.root,self.now)
        self.assertEqual(set(board["markets"]),{"gate:A_USDT","gate:B_USDT","gate:C_USDT"})
        self.assertEqual(self.provider.submit.call_args.kwargs,{"reserve_seconds":pool.RESERVE})
        self.provider.poll.return_value=("pending",None)
        self.assertEqual(self.cycle(),"pending")
        counts=[{"00":240,"01":80,"10":110,"11":82} for _ in range(3)]
        self.provider.poll.return_value=("completed",counts,"2027-01-01T00:00:00Z",2)
        self.assertEqual(self.cycle(),"completed")
        board=pool.market_pool_status(self.root,self.now)
        self.assertEqual(board["completed"],1)
        self.assertEqual(board["state"],"completed")
        self.assertEqual(board["screen_state"],"submitted")
        self.assertEqual(board["latest"]["slot"],board["screen_slot"])
        self.assertEqual(len(board["latest"]["comparisons"]),3)
        self.assertTrue(all(row["physical_expected_regret"]>=0 for row in board["latest"]["comparisons"]))
        self.assertEqual(self.cycle(),"already_screened")
        self.assertEqual(self.provider.submit.call_count,1)

    def test_team_context_only_shows_completed_physical_receipts_seen_by_now(self):
        from engines.quantum.team_evidence import for_team, market_receipt

        self.assertEqual(self.cycle(), "submitted")
        self.assertNotIn("markets", market_receipt(self.root, self.now))
        histograms = [{"00": 400, "01": 112} for _ in range(3)]
        self.provider.poll.return_value = ("completed", histograms, None, 2)
        self.assertEqual(self.cycle(), "completed")
        self.assertNotIn("markets", market_receipt(self.root, self.now - 1))
        context = for_team(self.root, self.now)
        report = context["market_research"]
        self.assertFalse(context["execution_authority"])
        self.assertFalse(report["execution_authority"])
        self.assertEqual(report["status"], "physical_receipt")
        self.assertEqual(report["shots"], 1536)
        self.assertEqual(report["markets"][0]["physical_mode"], 0)
        self.assertIn("classical_optima", report["markets"][0])
        self.assertEqual(report["received_at"], self.now)
        with closing(sqlite3.connect(self.root / pool.FOLDER / "market.sqlite3")) as db, db:
            db.execute("UPDATE jobs SET backend='ibm_qasm_simulator'")
        self.assertNotIn("markets", market_receipt(self.root, self.now))

    def test_uncertain_ack_never_resubmits(self):
        self.provider.submit.side_effect=TimeoutError()
        self.assertEqual(self.cycle(),"awaiting_reconciliation")
        self.provider.find.return_value=None
        self.assertEqual(self.cycle(),"awaiting_reconciliation")
        self.provider.find.return_value=("research-job","ibm_backend")
        self.provider.poll.return_value=("pending",None)
        self.assertEqual(self.cycle(),"pending")
        self.assertEqual(self.provider.submit.call_count,1)

    def test_insufficient_free_credit_or_priority_blocks_submission(self):
        self.provider.connection_probe.return_value=pool.RESERVE
        self.assertEqual(self.cycle(),"reserve_protected")
        self.provider.submit.assert_not_called()
        with closing(sqlite3.connect(self.root/"qpu-evidence.sqlite3")) as db, db:
            db.execute("CREATE TABLE jobs(status)")
            db.execute("INSERT INTO jobs VALUES('pending')")
        self.assertTrue(pool.has_priority_work(self.root))

    def test_quota_shrinking_during_compilation_is_not_billable(self):
        self.provider.submit.side_effect=ReserveProtected()
        self.assertEqual(self.cycle(),"reserve_protected")
        board=pool.market_pool_status(self.root,self.now)
        self.assertEqual(board["latest"]["state"],"not_submitted")
        self.assertEqual(board["latest"]["used_seconds"],0)

    def test_disabled_and_malformed_consent_do_not_contact_provider(self):
        self.policy.write_text('{"ibm_open":"true"}')
        self.assertEqual(self.cycle(),"ibm_open_not_enabled")
        self.factory.assert_not_called()

    def test_invalid_histogram_never_counts_a_comparison(self):
        self.assertEqual(self.cycle(),"submitted")
        self.provider.poll.return_value=("completed",[{"00":12}]*3,None,2)
        self.assertEqual(self.cycle(),"invalid_readout")
        board=pool.market_pool_status(self.root,self.now)
        self.assertEqual(board["completed"],0)
        self.assertEqual(board["latest"]["comparisons"],[])

    def test_spark_projection_expires_and_rejects_modified_snapshot(self):
        self.assertEqual(self.cycle(), "submitted")
        offers=pool.supplemental_offers(self.root,self.now)
        self.assertEqual(len(offers),3)
        self.assertFalse(any(p.weekly for p in offers))
        self.assertEqual(pool.supplemental_offers(self.root,self.now+pool.INTERVAL),[])
        with closing(sqlite3.connect(self.root/pool.FOLDER/"market.sqlite3")) as db,db:
            db.execute("UPDATE screens SET snapshot_hash='changed'")
        self.assertEqual(pool.supplemental_offers(self.root,self.now),[])

    def test_budget_reserves_uncertain_usage_and_never_uses_future_rows(self):
        self.assertEqual(self.cycle(),"submitted")
        path=self.root/pool.FOLDER/"market.sqlite3"
        with closing(sqlite3.connect(path)) as db,db:
            db.execute("UPDATE jobs SET state='completed',reserved=reserved-100000,used_seconds=119")
            db.execute("DELETE FROM screens")
        self.assertEqual(self.cycle(),"research_budget_limit")
        self.assertEqual(self.provider.submit.call_count,1)
