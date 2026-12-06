import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path

from paper_trading import opportunity_recovery as recovery


def claim_in_process(strategy, wallet_path, gate, output):
    @contextmanager
    def wallet():
        with closing(sqlite3.connect(wallet_path)) as db:
            yield db
    gate.wait(10)
    output.put(recovery.claim(strategy,wallet,113))


class OpportunityRecovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "strategy.sqlite3"
        self.wallet_path = Path(temp.name) / "wallet.sqlite3"
        with recovery.connection(self.path) as db:
            recovery.schema(db)
        with self.wallet() as db, db:
            db.execute("CREATE TABLE market_fills(request_id TEXT PRIMARY KEY)")

    @contextmanager
    def wallet(self):
        with closing(sqlite3.connect(self.wallet_path)) as db:
            yield db

    def test_pending_without_fill_can_be_reexamined_twice_until_its_original_deadline(self):
        recovery.remember(self.path, "same", "a:A", "buy", 100, 145)
        self.assertEqual(recovery.claim(self.path, self.wallet, 111), {})
        self.assertEqual(recovery.claim(self.path, self.wallet, 112), {"a:A": ("same", "buy",145,"")})
        self.assertEqual(recovery.claim(self.path, self.wallet, 112), {})
        recovery.remember(self.path, "same", "a:A", "buy", 115, 400)
        self.assertEqual(recovery.claim(self.path, self.wallet, 124), {"a:A": ("same", "buy",145,"")})
        self.assertEqual(recovery.claim(self.path, self.wallet, 140), {})
        with recovery.connection(self.path) as db:
            self.assertEqual(db.execute("SELECT deadline,attempts FROM opportunity_rechecks").fetchone(), (145,2))
        self.assertEqual(recovery.claim(self.path, self.wallet, 146), {})

    def test_crash_after_wallet_commit_or_permanent_veto_never_requeues_a_buy(self):
        for key in ("committed", "veto", "live"):
            recovery.remember(self.path, key, "a:" + key, "buy", 100, 200)
        with self.wallet() as db, db:
            db.execute("INSERT INTO market_fills VALUES('committed')")
        recovery.forget(self.path,"veto")
        self.assertEqual(recovery.claim(self.path, self.wallet, 113), {"a:live": ("live","buy",200,"")})
        with recovery.connection(self.path) as db:
            self.assertEqual(db.execute("SELECT id FROM opportunity_rechecks WHERE attempts<? AND closed=0",
                                        (recovery.MAX_RESAMPLES,)).fetchall(), [("live",)])

    def test_sells_first_same_market_deduplicated_and_expired_theses_do_not_reopen(self):
        for key, market, side, end in (("old", "a:old", "buy",110),
                                        ("b1", "a:one", "buy",150),
                                        ("b2", "a:two", "buy",155),
                                        ("s1", "a:sale", "sell",165)):
            recovery.remember(self.path,key,market,side,100,end)
        self.assertEqual(list(recovery.claim(self.path,self.wallet,112)),
                         ["a:sale","a:one"])
        self.assertEqual(recovery.claim(self.path,self.wallet,200), {})

    def test_unavailable_optional_recheck_queue_does_not_hold_normal_market_scan(self):
        broken = self.path.parent / "absent" / "db"
        with self.assertLogs(recovery.logger, level="WARNING"):
            self.assertEqual(recovery.claim(broken, self.wallet, 101), {})

    def test_active_normal_market_is_not_displaced_or_resampled_twice(self):
        recovery.remember(self.path, "a", "a:live", "sell", 100, 180)
        self.assertEqual(recovery.claim(self.path,self.wallet,113,{"a:live"}), {})
        self.assertEqual(recovery.claim(self.path,self.wallet,114), {"a:live": ("a","sell",180,"")})

    def test_restarting_never_revives_a_historical_proposal(self):
        with recovery.connection(self.path) as db:
            recovery.restore(db,"old","a:old","buy",20,200,150)
            recovery.restore(db,"future","a:future","buy",155,200,150)
            recovery.restore(db,"valid","a:open","sell",100,170,150)
        self.assertEqual(recovery.claim(self.path,self.wallet,151), {"a:open":("valid","sell",170,"")})

    def test_first_eight_normal_markets_do_not_hide_displaced_ninth_or_a_sale(self):
        normal={f"m:{i}" for i in range(8)}
        for i in range(10):
            recovery.remember(self.path,f"k{i}",f"m:{i}","buy" if i!=9 else "sell",100,150+i)
        self.assertEqual(list(recovery.claim(self.path,self.wallet,112,normal)),["m:9","m:8"])

    def test_two_scheduler_processes_cannot_claim_one_signal_twice_in_the_same_pass(self):
        import multiprocessing
        context=multiprocessing.get_context("spawn")
        gate=context.Barrier(2)
        output=context.Queue()
        recovery.remember(self.path,"sig","a:one","buy",100,160)
        procs=[context.Process(target=claim_in_process,args=(self.path,self.wallet_path,gate,output))
               for _ in range(2)]
        try:
            for proc in procs:
                proc.start()
            outcomes=[output.get(timeout=20) for _ in procs]
            for proc in procs:
                proc.join(10)
                self.assertEqual(proc.exitcode,0)
        finally:
            for proc in procs:
                if proc.is_alive():
                    proc.terminate()
                    proc.join(5)
            output.close()
        self.assertEqual(sum(bool(result) for result in outcomes),1)
        with recovery.connection(self.path) as db:
            self.assertEqual(db.execute("SELECT attempts FROM opportunity_rechecks").fetchone()[0],1)

    def test_a_later_native_veto_survives_reconciliation_of_an_older_pending_attempt(self):
        recovery.remember(self.path,"same","a:one","buy",100,170)
        recovery.forget(self.path,"same")
        with recovery.connection(self.path) as db:
            recovery.restore(db,"same","a:one","buy",100,170,115)
        self.assertEqual(recovery.claim(self.path,self.wallet,120), {})

    def test_winning_transaction_is_credited_only_for_its_exact_automatic_order(self):
        with self.wallet() as db,db:
            for column in ("market_key","side","origin","receipt"):
                db.execute("ALTER TABLE market_fills ADD COLUMN "+column+" TEXT")
            db.execute("INSERT INTO market_fills VALUES(?,?,?,?,?)",
                       ("same","a:pair","buy","automatic",'{"id":"fill-first","quantity":"1.5"}'))
            db.execute("INSERT INTO market_fills VALUES(?,?,?,?,?)",
                       ("manual","a:pair","buy","manual",'{"id":"manual"}'))
        self.assertIsNone(recovery.committed_fill(self.wallet,"same","a:pair","sell"))
        self.assertIsNone(recovery.committed_fill(self.wallet,"same","other","buy"))
        self.assertIsNone(recovery.committed_fill(self.wallet,"manual","a:pair","buy"))
        self.assertEqual(recovery.committed_fill(self.wallet,"same","a:pair","buy")["id"],"fill-first")

    def test_stale_completion_cannot_close_new_pass_or_reopen_new_wait(self):
        recovery.remember(self.path,"same","a:T","buy",100,165,revision="a",seq=4)
        recovery.remember(self.path,"same","a:T","buy",101,165,revision="b",seq=7)
        recovery.forget(self.path,"same","a")
        self.assertEqual(recovery.claim(self.path,self.wallet,114),{"a:T":("same","buy",165,"b")})
        recovery.forget(self.path,"same","b")
        recovery.remember(self.path,"same","a:T","buy",100,165,revision="a",seq=4)
        self.assertEqual(recovery.claim(self.path,self.wallet,130),{})

    def test_older_attempt_never_replaces_newer_attempt_or_marks_its_receipt_rejected(self):
        import json
        def encoded(seq):
            return json.dumps({"qwen_final":{"pretrade_consensus":{"seq":seq}}})
        with recovery.connection(self.path) as db:
            db.execute("CREATE TABLE attempts(id TEXT PRIMARY KEY,market TEXT,job TEXT,side TEXT,at REAL,status TEXT,receipt TEXT)")
        for when,seq,expected in ((100,4,True),(101,7,True),(100,4,False)):
            with recovery.connection(self.path) as db:
                self.assertEqual(recovery.track_attempt(db,"same","a:T",None,"buy",when,encoded(seq)),expected)
        with recovery.connection(self.path) as db:
            changed=db.execute("UPDATE attempts SET status='rejected' WHERE id=? AND status='pending' AND receipt=?",
                               ("same",encoded(4))).rowcount
            self.assertEqual(changed,0)
            self.assertEqual(db.execute("SELECT status,receipt FROM attempts WHERE id='same'").fetchone(),("pending",encoded(7)))

    def test_separate_per_grant_outcomes_survive_attempt_rotation_and_rollback(self):
        key="auto-reroute"
        def proposal(t,seq,digest):
            return dict(action="pass",at=t,pretrade_consensus=dict(policy="hp-specialists-on-demand-v1",
                request_id=key,status="timely",seq=seq,proposal_hash=digest))
        a=proposal(100,410,"a"*64)
        b=proposal(101,412,"b"*64)
        with recovery.connection(self.path) as db:
            recovery.record_outcome(db,key,a,100.5,"requote","Cambio de precio: 1 céntimo")
        recovery.remember(self.path,key,"a:T","buy",101,155,revision="b"*64,seq=412)
        with recovery.connection(self.path) as db:
            recovery.record_outcome(db,key,b,102,"rejected","Límite")
            recovery.record_outcome(db,key,a,103,"rejected","El recibo antiguo no cubre esta orden")
        with self.assertRaises(RuntimeError):
            with recovery.connection(self.path) as db:
                recovery.record_outcome(db,key,proposal(103,414,"c"*64),103,"retryable","503")
                raise RuntimeError("rollback")
        with recovery.connection(self.path) as db:
            self.assertEqual(db.execute("SELECT seq,state,reason FROM opportunity_outcomes ORDER BY seq").fetchall(),
                             [(410,"requote","Cambio de precio: 1 céntimo"),(412,"rejected","Límite")])
            late=proposal(99,408,"0"*64)
            recovery.record_outcome(db,key,late,104,"rejected","Revisión antigua")
            self.assertEqual(db.execute("SELECT state FROM opportunity_outcomes WHERE seq=408").fetchone()[0],
                             "superseded")

    def test_exact_ticket_can_be_reused_only_up_to_its_expiry(self):
        from datetime import datetime,timezone
        preview={"quote_id":"a"*48,"expires_at":datetime.fromtimestamp(125,timezone.utc).isoformat()}
        self.assertTrue(recovery.current_ticket(preview,124.9))
        self.assertFalse(recovery.current_ticket(preview,125))
        self.assertFalse(recovery.current_ticket(dict(preview,quote_id="wrong"),124))
        self.assertFalse(recovery.current_ticket({"quote_id":preview["quote_id"]},124))

    def test_optional_cleanup_failure_cannot_hide_an_already_committed_fill(self):
        with self.assertLogs(recovery.logger,level="WARNING"):
            recovery.completed(self.path.parent/"absent"/"db","confirmed")
